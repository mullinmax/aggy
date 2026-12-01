"""Source suggestions for a feed: read them, ask for more, add or dismiss one.

The work happens in ``discovery.suggest``, nightly and when asked; these
routes only read its results and record the person's answers.
"""

import threading

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException

from db.feed import Feed
from db.source import Source
from db.user import User
from discovery.options import OptionError, source_from_option
from discovery.suggest import (
    KIND_FOLLOWED,
    MIN_VOTES,
    STATUS_ADDED,
    STATUS_DISMISSED,
    STATUS_SUGGESTED,
    decide,
    is_running,
    read_suggestion,
    run_suggestions,
    shown_suggestions,
    votes_in,
)
from db.base import get_db_con
from ingest.jobs import ingest_source_now
from route_models.acknowledge import AcknowledgeResponse
from route_models.extension import SourceOption
from route_models.source import SourceRouteModel
from route_models.source_suggestion import (
    SourceSuggestionResponse,
    SourceSuggestionsResponse,
)
from routers.auth import authenticate

suggestion_router = APIRouter()

_KIND_TYPES = {
    "subreddit": "Subreddit",
    "reddit_user": "Reddit user",
    "youtube_channel": "YouTube channel",
    "bluesky": "Bluesky account",
    "domain": "Website",
}


def _require_feed(user: User, feed_hash: str) -> Feed:
    feed = Feed.read(user_hash=user.name_hash, name_hash=feed_hash)
    if feed is None:
        raise HTTPException(status_code=404, detail="Feed not found")
    return feed


def _why(row: dict) -> str:
    evidence = row.get("evidence") or {}
    if row["kind"] == KIND_FOLLOWED:
        return f"You already follow it in {row.get('origin_feed_name') or 'another feed'}."
    ups = evidence.get("ups") or 0
    noun = "article" if ups == 1 else "articles"
    origins = set(evidence.get("origins") or ["link"])
    if origins == {"reddit_discussion"}:
        were = "was" if ups == 1 else "were"
        return f"{ups} {noun} you upvoted {were} also posted there."
    if origins == {"youtube_related"}:
        return f"YouTube shows it next to {ups} video{'' if ups == 1 else 's'} you upvoted."
    if origins == {"video_link"}:
        return f"Its videos appear in {ups} {noun} you upvoted."
    if origins == {"link"}:
        return f"Linked from {ups} {noun} you upvoted."
    return f"Connected to {ups} {noun} you upvoted."


def _source_type(row: dict) -> str:
    option = row.get("option") or {}
    if row["kind"] == KIND_FOLLOWED:
        return "Followed elsewhere"
    if option.get("strategy") == "rss":
        return "RSS feed"
    return option.get("template_name") or _KIND_TYPES.get(row["kind"], row["kind"])


def _to_response(feed: Feed, row: dict) -> SourceSuggestionResponse:
    evidence = row.get("evidence") or {}
    found_in = evidence.get("found_in_feed")
    return SourceSuggestionResponse(
        candidate_key=row["candidate_key"],
        kind=row["kind"],
        label=row["label"],
        source_type=_source_type(row),
        sample_hits=row["sample_hits"] or 0,
        sample_size=row["sample_size"] or 0,
        why=_why(row),
        titles=evidence.get("titles") or [],
        followed_in_feed_name=(
            row.get("origin_feed_name") if row["kind"] == KIND_FOLLOWED else None
        ),
        found_in_feed_name=(
            row.get("found_in_feed_name")
            if found_in and found_in != feed.name_hash
            else None
        ),
        checked_at=row["checked_at"],
    )


@suggestion_router.get(
    "/list",
    summary="Sources suggested for a feed",
    response_model=SourceSuggestionsResponse,
)
def list_suggestions(
    feed_name_hash: str, user: User = Depends(authenticate)
) -> SourceSuggestionsResponse:
    feed = _require_feed(user, feed_name_hash)
    with get_db_con() as cur:
        cur.execute(
            "SELECT MAX(checked_at) AS last FROM source_suggestions "
            "WHERE user_hash = %s AND feed_hash = %s",
            (user.name_hash, feed.name_hash),
        )
        last = cur.fetchone()["last"]
    return SourceSuggestionsResponse(
        suggestions=[
            _to_response(feed, row)
            for row in shown_suggestions(user.name_hash, feed.name_hash)
        ],
        votes=votes_in(feed),
        votes_needed=MIN_VOTES,
        checking=is_running(user.name_hash),
        last_checked_at=last,
    )


@suggestion_router.post(
    "/refresh",
    summary="Look for new source suggestions for a feed now",
    response_model=AcknowledgeResponse,
)
def refresh_suggestions(
    feed_name_hash: str, user: User = Depends(authenticate)
) -> AcknowledgeResponse:
    feed = _require_feed(user, feed_name_hash)
    if not is_running(user.name_hash):
        # its own thread rather than a background task: a pass fetches several
        # sites and can take a minute, which a request worker shouldn't hold
        threading.Thread(
            target=run_suggestions, args=(user.name_hash, feed.name_hash), daemon=True
        ).start()
    return AcknowledgeResponse()


def _require_suggestion(user: User, feed: Feed, candidate_key: str) -> dict:
    row = read_suggestion(user.name_hash, feed.name_hash, candidate_key)
    if row is None or row["status"] != STATUS_SUGGESTED:
        raise HTTPException(status_code=404, detail="Suggestion not found")
    return row


@suggestion_router.post(
    "/dismiss",
    summary="Not interested: hide a suggestion for good",
    response_model=AcknowledgeResponse,
)
def dismiss_suggestion(
    feed_name_hash: str, candidate_key: str, user: User = Depends(authenticate)
) -> AcknowledgeResponse:
    feed = _require_feed(user, feed_name_hash)
    _require_suggestion(user, feed, candidate_key)
    decide(user.name_hash, feed.name_hash, candidate_key, STATUS_DISMISSED)
    return AcknowledgeResponse()


@suggestion_router.post(
    "/add",
    summary="Add a suggested source to its feed",
    response_model=SourceRouteModel,
)
def add_suggestion(
    feed_name_hash: str,
    candidate_key: str,
    background_tasks: BackgroundTasks,
    source_name: str = None,
    user: User = Depends(authenticate),
) -> SourceRouteModel:
    feed = _require_feed(user, feed_name_hash)
    row = _require_suggestion(user, feed, candidate_key)
    name = (source_name or row["label"]).strip()
    if not name:
        raise HTTPException(status_code=422, detail="Source name cannot be empty")

    if row["kind"] == KIND_FOLLOWED:
        try:
            origin = Source.read(
                user_hash=user.name_hash,
                feed_hash=row["origin_feed_hash"],
                source_hash=row["origin_source_hash"],
            )
        except ValueError:
            raise HTTPException(status_code=404, detail="That source no longer exists")
        source = Source(
            user_hash=user.name_hash,
            feed_hash=feed.name_hash,
            name=name,
            url=origin.url,
            template_name_hash=origin.template_name_hash,
            template_parameters=origin.template_parameters,
            ingest_interval_minutes=origin.ingest_interval_minutes,
            kind=origin.kind,
            config=origin.config,
        )
    else:
        try:
            source = source_from_option(
                user.name_hash, feed.name_hash, SourceOption(**row["option"]), name
            )
        except OptionError as e:
            raise HTTPException(status_code=e.status, detail=str(e))

    if source.exists():
        raise HTTPException(
            status_code=409,
            detail=f'A source named "{name}" already exists in this feed. Pick a different name.',
        )
    feed.add_source(source)
    decide(user.name_hash, feed.name_hash, candidate_key, STATUS_ADDED)
    background_tasks.add_task(ingest_source_now, source)
    return SourceRouteModel.from_db_model(source)
