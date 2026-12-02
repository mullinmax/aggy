"""The "Consider removing" review and the actions it offers."""

import uuid
from datetime import datetime, timedelta, timezone

from db.base import get_db_con
from db.feed import Feed
from db.item import ItemStrict
from db.item_state import ItemState
from db.source import Source
from db.source_attempt import record_attempt
from db.source_review import (
    DOWNVOTED_MIN_VOTES,
    QUIET_DAYS,
    QUIET_MAX_DAYS,
    QUIET_MIN_DAYS,
    REASON_BROKEN,
    REASON_DOWNVOTED,
    REASON_QUIET,
    quiet_threshold_days,
    remove_source_articles,
    review_feed_sources,
    snooze,
)
from ingest.jobs import source_ingestion_job
from tests.testing_utils import build_api_request_args


def _source(feed: Feed, name: str = None) -> Source:
    source = Source(
        user_hash=feed.user_hash,
        feed_hash=feed.name_hash,
        name=name or f"Source {uuid.uuid4()}",
        url=f"http://example.com/{uuid.uuid4()}",
    )
    feed.add_source(source)
    return source


def _item(source: Source, feed: Feed, published=None) -> ItemStrict:
    item = ItemStrict(
        url=f"http://example.com/{uuid.uuid4()}",
        title="An article",
        domain="example.com",
        excerpt="",
        content="",
        date_published=published or datetime.now(timezone.utc),
    )
    item.create()
    source.add_items(item)
    feed.add_items(item)
    return item


def _vote(feed: Feed, item: ItemStrict, score: float) -> None:
    ItemState(
        item_url_hash=item.url_hash,
        user_hash=feed.user_hash,
        feed_hash=feed.name_hash,
        score=score,
        score_date=datetime.now(timezone.utc),
    ).create()


def _age_source(source: Source, days: int) -> None:
    with get_db_con() as cur:
        cur.execute(
            "UPDATE sources SET created_at = NOW() - make_interval(days => %s) "
            "WHERE user_hash = %s AND feed_hash = %s AND name_hash = %s",
            (days, source.user_hash, source.feed_hash, source.name_hash),
        )


def _reasons(feed: Feed) -> dict:
    return {
        row["name"]: {r["kind"] for r in row["reasons"]}
        for row in review_feed_sources(feed.user_hash, feed.name_hash)
    }


def _feed_item_hashes(feed: Feed) -> set:
    return set(feed.item_url_hashes())


def test_healthy_source_is_not_flagged(existing_feed):
    source = _source(existing_feed)
    _age_source(source, 200)
    _item(source, existing_feed)
    assert _reasons(existing_feed) == {}


def test_quiet_source_is_flagged(existing_feed):
    source = _source(existing_feed, "Old blog")
    _age_source(source, 400)
    _item(
        source,
        existing_feed,
        published=datetime.now(timezone.utc) - timedelta(days=200),
    )
    assert _reasons(existing_feed) == {"Old blog": {REASON_QUIET}}


def test_new_source_with_old_articles_is_not_quiet(existing_feed):
    # added yesterday from an archive: nothing to judge yet
    source = _source(existing_feed)
    _item(
        source,
        existing_feed,
        published=datetime.now(timezone.utc) - timedelta(days=200),
    )
    assert _reasons(existing_feed) == {}


def _days_ago(days: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)


def _history(source: Source, feed: Feed, last_post_days_ago: float, gaps) -> None:
    """Articles ending ``last_post_days_ago`` days ago, spaced by ``gaps``."""
    at = last_post_days_ago
    _item(source, feed, published=_days_ago(at))
    for gap in gaps:
        at += gap
        _item(source, feed, published=_days_ago(at))


def _summaries(feed: Feed) -> dict:
    return {
        row["name"]: [r["summary"] for r in row["reasons"]]
        for row in review_feed_sources(feed.user_hash, feed.name_hash)
    }


def test_threshold_follows_the_rhythm():
    # steady poster: four of its gaps
    assert quiet_threshold_days(20, 10.0, 1.0) == 40
    # bursty: the spread sets the bar
    assert quiet_threshold_days(20, 10.0, 20.0) == 90
    # daily poster still gets the floor
    assert quiet_threshold_days(20, 1.0, 0.2) == QUIET_MIN_DAYS
    # one huge hiatus cannot push it past the cap
    assert quiet_threshold_days(20, 60.0, 400.0) == QUIET_MAX_DAYS
    # too little history: the fixed bar, or four of whatever mean there is
    assert quiet_threshold_days(0, None, None) == QUIET_DAYS
    assert quiet_threshold_days(2, 5.0, 1.0) == QUIET_DAYS
    assert quiet_threshold_days(2, 50.0, 1.0) == 200


def test_slow_poster_within_its_rhythm_is_not_quiet(existing_feed):
    # posts about every six months, last one three months ago
    source = _source(existing_feed, "Slow blog")
    _age_source(source, 1500)
    _history(source, existing_feed, 90, [180, 170, 190, 185, 175, 180])
    assert _reasons(existing_feed) == {}


def test_regular_poster_far_past_its_rhythm_is_quiet(existing_feed):
    # posted every 3 days, nothing for 60
    source = _source(existing_feed, "Went silent")
    _age_source(source, 400)
    _history(source, existing_feed, 60, [3, 3, 4, 2, 3, 3, 3, 4])
    summaries = _summaries(existing_feed)
    assert list(summaries) == ["Went silent"]
    assert "60 days" in summaries["Went silent"][0]
    assert "every 3 days" in summaries["Went silent"][0]


def test_bursty_poster_gets_more_room(existing_feed):
    # mean gap ~13 days but very uneven; 60 days of silence is within reach
    source = _source(existing_feed, "Bursty")
    _age_source(source, 400)
    _history(source, existing_feed, 60, [1, 1, 1, 70, 1, 1, 1, 1, 30])
    assert _reasons(existing_feed) == {}


def test_failing_checks_are_not_quietness(existing_feed):
    # looks silent, but every check we have failed: that is broken, not quiet
    source = _source(existing_feed, "Unreachable")
    _age_source(source, 400)
    _history(source, existing_feed, 60, [3, 3, 3, 3, 3, 3])
    for _ in range(3):
        record_attempt(
            source.user_hash,
            source.feed_hash,
            source.name_hash,
            "example.com",
            "error",
            "HTTP 404",
        )
    assert _reasons(existing_feed) == {"Unreachable": {REASON_BROKEN}}


def test_skipped_checks_are_not_quietness(existing_feed):
    source = _source(existing_feed)
    _age_source(source, 400)
    _history(source, existing_feed, 60, [3, 3, 3, 3, 3, 3])
    for _ in range(5):
        record_attempt(
            source.user_hash,
            source.feed_hash,
            source.name_hash,
            "example.com",
            "skipped",
        )
    assert _reasons(existing_feed) == {}


def test_last_ingest_error_without_history_is_not_quietness(existing_feed):
    source = _source(existing_feed)
    _age_source(source, 400)
    _history(source, existing_feed, 200, [3, 3, 3, 3, 3, 3])
    source.mark_ingest_error("HTTP 404")
    assert _reasons(existing_feed) == {}


def test_working_check_confirms_quiet(existing_feed):
    source = _source(existing_feed, "Checked")
    _age_source(source, 400)
    _history(source, existing_feed, 60, [3, 3, 3, 3, 3, 3])
    for outcome in ("ok", "error"):
        record_attempt(
            source.user_hash,
            source.feed_hash,
            source.name_hash,
            "example.com",
            outcome,
        )
    assert _reasons(existing_feed) == {"Checked": {REASON_QUIET}}


def test_source_that_never_posted(existing_feed):
    source = _source(existing_feed, "Empty")
    _age_source(source, QUIET_DAYS + 5)
    assert _reasons(existing_feed) == {"Empty": {REASON_QUIET}}
    _age_source(source, QUIET_DAYS - 5)
    assert _reasons(existing_feed) == {}


def test_broken_source_is_flagged(existing_feed):
    source = _source(existing_feed, "Dead site")
    for _ in range(3):
        record_attempt(
            source.user_hash,
            source.feed_hash,
            source.name_hash,
            "example.com",
            "error",
            "HTTP 500",
        )
    assert _reasons(existing_feed) == {"Dead site": {REASON_BROKEN}}


def test_one_success_means_not_broken(existing_feed):
    source = _source(existing_feed)
    for outcome in ("error", "error", "error", "ok"):
        record_attempt(
            source.user_hash,
            source.feed_hash,
            source.name_hash,
            "example.com",
            outcome,
        )
    assert _reasons(existing_feed) == {}


def test_downvoted_source_is_flagged(existing_feed):
    source = _source(existing_feed, "Not for me")
    items = [_item(source, existing_feed) for _ in range(DOWNVOTED_MIN_VOTES)]
    _vote(existing_feed, items[0], 1)
    for item in items[1:]:
        _vote(existing_feed, item, -1)
    assert _reasons(existing_feed) == {"Not for me": {REASON_DOWNVOTED}}


def test_too_few_votes_is_not_downvoted(existing_feed):
    source = _source(existing_feed)
    for _ in range(DOWNVOTED_MIN_VOTES - 1):
        _vote(existing_feed, _item(source, existing_feed), -1)
    assert _reasons(existing_feed) == {}


def test_snoozed_and_paused_sources_are_left_out(existing_feed):
    snoozed = _source(existing_feed)
    paused = _source(existing_feed)
    for source in (snoozed, paused):
        _age_source(source, 400)
    snooze(snoozed)
    paused.set_paused(True)
    assert _reasons(existing_feed) == {}


def test_remove_source_articles_keeps_shared_voted_and_listed(
    existing_feed, existing_list
):
    source = _source(existing_feed)
    other = _source(existing_feed)
    only_here = _item(source, existing_feed)
    shared = _item(source, existing_feed)
    other.add_items(shared)
    voted = _item(source, existing_feed)
    _vote(existing_feed, voted, 1)
    listed = _item(source, existing_feed)
    existing_list.add_item(listed.url_hash)

    removed = remove_source_articles(source)
    existing_feed.delete_source(source)

    assert removed == 1
    remaining = _feed_item_hashes(existing_feed)
    assert only_here.url_hash not in remaining
    assert {shared.url_hash, voted.url_hash, listed.url_hash} <= remaining
    # the article itself is still stored; only its place in the feed went
    assert ItemStrict.read(url_hash=only_here.url_hash) is not None


def test_paused_source_is_not_ingested(existing_feed, monkeypatch):
    source = _source(existing_feed)
    source.set_paused(True)
    calls = []
    monkeypatch.setattr("ingest.jobs._ingest_with_circuit", lambda s: calls.append(s))
    source_ingestion_job()
    assert calls == []
    assert existing_feed.sources == []

    source.set_paused(False)
    source_ingestion_job()
    assert [s.name for s in calls] == [source.name]


def test_routes(client, token, existing_feed):
    source = _source(existing_feed, "Dead site")
    for _ in range(3):
        record_attempt(
            source.user_hash,
            source.feed_hash,
            source.name_hash,
            "example.com",
            "error",
            "HTTP 500",
        )
    params = {"feed_name_hash": existing_feed.name_hash}
    response = client.get(
        **build_api_request_args(path="/feed/source_review", token=token, params=params)
    )
    assert response.status_code == 200
    body = response.json()
    assert body[0]["source"]["source_name"] == "Dead site"
    assert body[0]["reasons"][0]["kind"] == REASON_BROKEN
    assert "HTTP 500" in body[0]["reasons"][0]["summary"]

    params["source_name_hash"] = source.name_hash
    response = client.post(
        **build_api_request_args(
            path="/source/pause", token=token, params={**params, "paused": True}
        )
    )
    assert response.status_code == 200
    assert response.json()["source_paused_at"] is not None

    response = client.post(
        **build_api_request_args(path="/source/keep", token=token, params=params)
    )
    assert response.status_code == 200

    item = _item(source, existing_feed)
    response = client.delete(
        **build_api_request_args(
            path="/source/delete",
            token=token,
            params={**params, "remove_articles": True},
        )
    )
    assert response.status_code == 200
    assert item.url_hash not in _feed_item_hashes(existing_feed)
