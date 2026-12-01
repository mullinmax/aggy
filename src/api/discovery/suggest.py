"""Suggesting new sources for a feed.

A pass for one account goes:

1. **Judges.** Every feed with enough votes gets its live model, fitted the
   way a retrain fits it (``ranking.engine._fit_live_model``), plus a reference:
   the scores that same model gives the feed's own recent articles. A sample
   is judged by how many of its posts score above the middle of that
   reference, which says "would rank in the top half of this feed" and is
   comparable across feeds whatever their models' scales.

   Sample posts arrive without what only a stored article has (its neighbours
   in the feed, an image vector, a source the model knows), so the judge's
   model is fitted, and the reference scored, with those taken away too. It
   judges what the posts are about, which is the only thing a source the feed
   has never seen can be judged on.

2. **Candidates.** What the feed's upvoted articles mention
   (``discovery.mentions``), weighed by votes, and the sources the person
   follows in their other feeds.

3. **Check.** A mention is resolved into a source the way the browser
   extension does (``bridge.recommend``), its recent posts fetched once and
   embedded in memory, and judged. A source followed elsewhere is judged on the
   articles aggy already stored from it, so it costs no request at all.

4. **The cross-feed rule.** A mention is judged by every feed's model, and is
   only suggested where it fits best: if another feed's model rates it clearly
   higher, it is suggested there (when good enough) and not here.

Results are written to ``source_suggestions``; the Add Source window only reads
them. Everything here is best-effort: a candidate that fails is marked and
retried on a later pass, and never stops the rest.
"""

import json
import logging
import threading
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import numpy as np

from bridge.recommend import recommend_sources
from config import config
from db.base import get_db_con
from db.feed import Feed
from db.item import ItemStrict
from db.source import Source
from discovery.mentions import (
    KIND_BLUESKY,
    KIND_DOMAIN,
    KIND_REDDIT_USER,
    KIND_SUBREDDIT,
    KIND_YOUTUBE_CHANNEL,
    mention_for_url,
)
from discovery.options import OptionError, source_from_option
from ingest.backends import get_backend
from neighbors.search import parse_embedding
from ranking.engine import (
    MIN_LABELS_TO_RANK,
    _FEED_ITEMS_SQL,
    _fit_live_model,
    _row_to_features,
    load_feed_features,
)
from ranking.models import ItemFeatures
from route_models.extension import SourceOption

# A feed's model needs this many votes before its opinion of a stranger means
# anything; below it the feed gets no suggestions.
MIN_VOTES = 12
# How many of a candidate's recent posts are judged, and the fewest that make
# a judgement.
SAMPLE_SIZE = 20
MIN_SAMPLE = 5
# How many of the feed's own recent articles make its reference.
REFERENCE_SIZE = 200
# A candidate is suggested when at least this share of its sample would rank
# in the top half of the feed, i.e. it does at least as well as the feed's
# average article.
MIN_SHARE = 0.5
# Another feed has to beat this one by this much for the cross-feed rule to
# send a candidate there instead.
CROSS_FEED_MARGIN = 0.1
# A mention needs at least this many upvoted articles behind it.
MIN_UPVOTED_MENTIONS = 2
# Per pass, per feed: how many mentions are fetched and judged, and how many
# sources from other feeds (cheap: no request) are judged.
MENTION_CHECKS_PER_PASS = 5
FOLLOWED_CHECKS_PER_PASS = 10
# Undecided candidates are judged again after this long.
RECHECK_DAYS = 30

STATUS_SUGGESTED = "suggested"
STATUS_NOT_A_FIT = "not_a_fit"
STATUS_BETTER_ELSEWHERE = "better_elsewhere"
STATUS_UNRESOLVABLE = "unresolvable"
STATUS_ERROR = "error"
STATUS_ADDED = "added"
STATUS_DISMISSED = "dismissed"
FINAL_STATUSES = (STATUS_ADDED, STATUS_DISMISSED)

KIND_FOLLOWED = "followed"

# Mentions that can be followed. A video only points at a channel;
# discovery.related looks up which, and stores the channel as its own mention.
_RESOLVABLE_KINDS = (
    KIND_SUBREDDIT,
    KIND_REDDIT_USER,
    KIND_YOUTUBE_CHANNEL,
    KIND_BLUESKY,
    KIND_DOMAIN,
)


# ---------- judging ----------


def _strip(features: ItemFeatures) -> ItemFeatures:
    """What a post looks like to the model before aggy has stored it."""
    features.neighbors = ()
    features.image_embedding = None
    features.source = None
    features.label = None
    features.label_date = None
    return features


# A post only counts when it is at least as close to something voted on in the
# feed as this share of the feed's own articles are: the bottom tenth of the
# feed is as far out as a post may be and still be judged on the model's word.
FAMILIARITY_PERCENTILE = 10


def _unit_rows(features: List[ItemFeatures]) -> np.ndarray:
    rows = np.asarray([f.embedding for f in features], dtype=float)
    norms = np.linalg.norm(rows, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return rows / norms


def _closeness(rows: np.ndarray, voted: np.ndarray, skip_self: bool = False) -> np.ndarray:
    """Each row's cosine similarity to its nearest voted article."""
    sims = rows @ voted.T
    if skip_self:
        # the feed's own voted articles are in both sets; their match with
        # themselves says nothing
        sims[sims > 0.9999] = -1.0
    return sims.max(axis=1)


@dataclass
class FeedJudge:
    feed: Feed
    model: object
    middle: float
    n_votes: int
    voted: np.ndarray
    familiar: float

    def judge(self, sample: List[ItemFeatures]) -> Tuple[int, int]:
        """(posts that would rank in the top half of this feed, posts judged).

        A model asked about something unlike anything it was fitted on
        answers with little more than its average, which can land on either
        side of the middle. So a post also has to resemble what the feed has
        voted on, as much as the feed's own articles do, before the model's
        score for it counts. A source that only fits another feed fails here.
        """
        scores, _ = self.model.predict(sample)
        close = _closeness(_unit_rows(sample), self.voted) >= self.familiar
        hits = (np.asarray(scores) > self.middle) & close
        return int(np.sum(hits)), len(sample)


def build_judge(feed: Feed) -> Optional[FeedJudge]:
    labeled = [f for f in load_feed_features(feed, labeled_only=True) if f.label is not None]
    if len(labeled) < max(MIN_VOTES, MIN_LABELS_TO_RANK):
        return None
    # Fitted on what a stranger's post can show, not on everything a stored
    # article carries: a model that leans on "which source" or "what did the
    # neighbours get" has nothing to go on for a source it has never seen,
    # and would rate every candidate the same.
    for f in labeled:
        label, label_date = f.label, f.label_date
        _strip(f)
        f.label, f.label_date = label, label_date
    model = _fit_live_model(labeled)
    if model is None:
        return None
    with get_db_con() as cur:
        cur.execute(
            _FEED_ITEMS_SQL + " ORDER BY c.added_at DESC LIMIT %s",
            (feed.user_hash, feed.name_hash, REFERENCE_SIZE),
        )
        rows = cur.fetchall()
    reference = [_strip(_row_to_features(row)) for row in rows]
    reference = [f for f in reference if f.embedding is not None]
    if len(reference) < MIN_SAMPLE:
        return None
    scores, _ = model.predict(reference)
    voted = _unit_rows([f for f in labeled if f.embedding is not None])
    familiar = float(
        np.percentile(
            _closeness(_unit_rows(reference), voted, skip_self=True),
            FAMILIARITY_PERCENTILE,
        )
    )
    return FeedJudge(
        feed=feed,
        model=model,
        middle=float(np.median(scores)),
        n_votes=len(labeled),
        voted=voted,
        familiar=familiar,
    )


def votes_in(feed: Feed) -> int:
    with get_db_con() as cur:
        cur.execute(
            "SELECT COUNT(*) AS n FROM feed_items c JOIN user_item_votes v "
            " ON v.user_hash = c.user_hash AND v.item_url_hash = c.item_url_hash "
            "WHERE c.user_hash = %s AND c.feed_hash = %s",
            (feed.user_hash, feed.name_hash),
        )
        return cur.fetchone()["n"]


# ---------- what a feed already follows ----------


def _source_keys(row: dict) -> set:
    """The candidate keys an existing source already covers."""
    keys = set()
    url = row.get("url") or ""
    mention = mention_for_url(url)
    if mention is not None:
        keys.add(f"{mention[0]}:{mention[1]}")
        if mention[0] == KIND_DOMAIN:
            host = mention[1]
            for prefix in ("feeds.", "feed.", "rss.", "blog."):
                if host.startswith(prefix):
                    keys.add(f"{KIND_DOMAIN}:{host[len(prefix):]}")
    params = row.get("template_parameters") or {}
    if isinstance(params, str):
        params = json.loads(params)
    if params.get("subreddit"):
        keys.add(f"{KIND_SUBREDDIT}:r/{params['subreddit'].lower().removeprefix('r/')}")
    if params.get("channel_id"):
        keys.add(f"{KIND_YOUTUBE_CHANNEL}:{params['channel_id']}")
    if params.get("handle"):
        keys.add(f"{KIND_BLUESKY}:@{params['handle'].lower().lstrip('@')}")
    if params.get("username") and "reddit" in url:
        keys.add(f"{KIND_REDDIT_USER}:u/{params['username'].lower()}")
    if "channel_id=" in url:
        keys.add(f"{KIND_YOUTUBE_CHANNEL}:{url.split('channel_id=')[1].split('&')[0]}")
    if params.get("url"):
        inner = mention_for_url(params["url"])
        if inner is not None:
            keys.add(f"{inner[0]}:{inner[1]}")
    return keys


def _feed_sources(user_hash: str) -> Dict[str, List[dict]]:
    with get_db_con() as cur:
        cur.execute(
            "SELECT feed_hash, name, name_hash, url, template_parameters, kind, "
            "paused_at, source_feed_hash FROM sources WHERE user_hash = %s",
            (user_hash,),
        )
        rows = cur.fetchall()
    by_feed: Dict[str, List[dict]] = {}
    for row in rows:
        by_feed.setdefault(row["feed_hash"], []).append(dict(row))
    return by_feed


# ---------- stored state ----------


def _existing(user_hash: str, feed_hash: str) -> Dict[str, dict]:
    """Candidates this feed has a row for that should not be checked again yet."""
    with get_db_con() as cur:
        cur.execute(
            "SELECT candidate_key, status, "
            " checked_at > NOW() - make_interval(days => %s) AS fresh "
            "FROM source_suggestions WHERE user_hash = %s AND feed_hash = %s",
            (RECHECK_DAYS, user_hash, feed_hash),
        )
        return {r["candidate_key"]: dict(r) for r in cur.fetchall()}


def _kind_factors(user_hash: str, feed_hash: str) -> Dict[str, float]:
    """The feedback loop: how often this feed's suggestions of each kind were
    added rather than dismissed, smoothed so one answer doesn't decide."""
    with get_db_con() as cur:
        cur.execute(
            "SELECT kind, COUNT(*) FILTER (WHERE status = 'added') AS added, "
            " COUNT(*) FILTER (WHERE status = 'dismissed') AS dismissed "
            "FROM source_suggestions WHERE user_hash = %s AND feed_hash = %s "
            "GROUP BY kind",
            (user_hash, feed_hash),
        )
        return {
            r["kind"]: (r["added"] + 1) / (r["added"] + r["dismissed"] + 2)
            for r in cur.fetchall()
        }


def _save(
    feed_hash: str,
    user_hash: str,
    candidate_key: str,
    kind: str,
    label: str,
    status: str,
    option: Optional[SourceOption] = None,
    origin: Optional[Tuple[str, str]] = None,
    evidence: Optional[dict] = None,
    hits: Optional[int] = None,
    sample_size: Optional[int] = None,
    better_feed_hash: Optional[str] = None,
    detail: Optional[str] = None,
) -> None:
    """Upsert one candidate's result. A person's answer is never overwritten."""
    with get_db_con() as cur:
        cur.execute(
            "INSERT INTO source_suggestions (user_hash, feed_hash, candidate_key, "
            " kind, label, status, option, origin_feed_hash, origin_source_hash, "
            " evidence, sample_size, sample_hits, better_feed_hash, detail, checked_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW()) "
            "ON CONFLICT (user_hash, feed_hash, candidate_key) DO UPDATE SET "
            " label = EXCLUDED.label, status = EXCLUDED.status, "
            " option = EXCLUDED.option, origin_feed_hash = EXCLUDED.origin_feed_hash, "
            " origin_source_hash = EXCLUDED.origin_source_hash, "
            " evidence = EXCLUDED.evidence, sample_size = EXCLUDED.sample_size, "
            " sample_hits = EXCLUDED.sample_hits, "
            " better_feed_hash = EXCLUDED.better_feed_hash, "
            " detail = EXCLUDED.detail, checked_at = NOW() "
            "WHERE source_suggestions.status NOT IN ('added', 'dismissed')",
            (
                user_hash,
                feed_hash,
                candidate_key,
                kind,
                label[:200],
                status,
                json.dumps(option.model_dump()) if option is not None else None,
                origin[0] if origin else None,
                origin[1] if origin else None,
                json.dumps(evidence) if evidence is not None else None,
                sample_size,
                hits,
                better_feed_hash,
                detail[:500] if detail else None,
            ),
        )


# ---------- candidates ----------


_MENTIONS_SQL = """
SELECT m.kind, m.target, MIN(m.example_url) AS example_url,
       COUNT(*) FILTER (WHERE v.score > 0) AS ups,
       COUNT(*) FILTER (WHERE v.score < 0) AS downs,
       (ARRAY_AGG(i.title ORDER BY v.score_date DESC)
          FILTER (WHERE v.score > 0 AND i.title IS NOT NULL))[1:3] AS titles,
       ARRAY_AGG(DISTINCT m.origin) FILTER (WHERE v.score > 0) AS origins
FROM feed_items c
JOIN item_mentions m ON m.item_url_hash = c.item_url_hash
JOIN items i ON i.url_hash = c.item_url_hash
JOIN user_item_votes v ON v.user_hash = c.user_hash
 AND v.item_url_hash = c.item_url_hash
WHERE c.user_hash = %s AND c.feed_hash = %s AND m.kind = ANY(%s)
GROUP BY m.kind, m.target
HAVING COUNT(*) FILTER (WHERE v.score > 0) >= %s
ORDER BY COUNT(*) FILTER (WHERE v.score > 0)
       - 0.5 * COUNT(*) FILTER (WHERE v.score < 0) DESC
LIMIT 200
"""


def mention_candidates(feed: Feed) -> List[dict]:
    with get_db_con() as cur:
        cur.execute(
            _MENTIONS_SQL,
            (feed.user_hash, feed.name_hash, list(_RESOLVABLE_KINDS), MIN_UPVOTED_MENTIONS),
        )
        rows = [dict(r) for r in cur.fetchall()]
    for row in rows:
        row["key"] = f"{row['kind']}:{row['target']}"
        row["weight"] = row["ups"] - 0.5 * row["downs"]
    return rows


def candidate_url(kind: str, target: str, example_url: str) -> str:
    if kind == KIND_SUBREDDIT:
        return f"https://www.reddit.com/{target}/"
    if kind == KIND_REDDIT_USER:
        return f"https://www.reddit.com/user/{target[2:]}/"
    if kind == KIND_YOUTUBE_CHANNEL:
        path = target if target.startswith("@") else f"channel/{target}"
        return f"https://www.youtube.com/{path}"
    if kind == KIND_BLUESKY:
        return f"https://bsky.app/profile/{target.lstrip('@')}"
    return f"https://{target}/"


def resolve(kind: str, target: str, example_url: str) -> Optional[SourceOption]:
    """The best way to follow a mentioned place, or None.

    Never a scrape: those need a person to check the selectors. And a video
    listing only for YouTube, since the generic extractor will "support"
    nearly any page.
    """
    url = candidate_url(kind, target, example_url)
    options = recommend_sources(url)["options"]
    for option in options:
        if option.strategy == "scrape":
            continue
        is_listing = option.template_parameters and "url" in option.template_parameters
        if is_listing and kind != KIND_YOUTUBE_CHANNEL:
            continue
        return option
    return None


def _embed(item) -> Optional[np.ndarray]:
    model = config.get("OLLAMA_EMBEDDING_MODEL", None)
    if model is None:
        return None
    try:
        strict = ItemStrict(
            url=item.url,
            title=item.title or "(untitled)",
            domain=item.domain or "",
            excerpt=item.excerpt or "",
            content=item.content or item.excerpt or "",
            author=item.author,
            date_published=item.date_published,
        )
        strict.add_embedding(model_name=model)
        return parse_embedding(strict.embeddings)
    except Exception as e:
        logging.info(f"Couldn't embed a sample post from {item.url}: {e}")
        return None


def fetch_sample(source: Source) -> List[ItemFeatures]:
    """A candidate's recent posts as model features, nothing stored."""
    items = get_backend(source.kind).fetch_items(source)[:SAMPLE_SIZE]
    sample = []
    for item in items:
        embedding = _embed(item)
        if embedding is None:
            continue
        sample.append(
            ItemFeatures(
                url_hash=str(item.url),
                embedding=embedding,
                author=item.author,
                date_published=item.date_published,
                has_image=bool(item.image_url),
                has_media=bool(item.media),
            )
        )
    return sample


def stored_sample(origin_feed_hash: str, source_hash: str, user_hash: str) -> List[ItemFeatures]:
    """A followed source's latest stored articles as features."""
    with get_db_con() as cur:
        cur.execute(
            "SELECT i.url_hash, i.embeddings, i.author, i.date_published, "
            " i.image_url, i.media FROM source_items si "
            "JOIN items i ON i.url_hash = si.item_url_hash "
            "WHERE si.user_hash = %s AND si.feed_hash = %s AND si.source_hash = %s "
            " AND i.embeddings IS NOT NULL "
            "ORDER BY si.added_at DESC LIMIT %s",
            (user_hash, origin_feed_hash, source_hash, SAMPLE_SIZE),
        )
        rows = cur.fetchall()
    return [
        ItemFeatures(
            url_hash=row["url_hash"],
            embedding=parse_embedding(row["embeddings"]),
            author=row["author"],
            date_published=row["date_published"],
            has_image=bool(row["image_url"]),
            has_media=bool(row["media"]),
        )
        for row in rows
    ]


# ---------- a pass ----------


@dataclass
class PassReport:
    checked: int = 0
    suggested: int = 0
    notes: List[str] = field(default_factory=list)


def _check_mention(
    judges: Dict[str, FeedJudge],
    feed: Feed,
    candidate: dict,
    covered_by_feed: Dict[str, set],
    report: PassReport,
) -> None:
    key, kind, target = candidate["key"], candidate["kind"], candidate["target"]
    evidence = {
        "ups": candidate["ups"],
        "downs": candidate["downs"],
        "titles": candidate["titles"] or [],
        "origins": candidate.get("origins") or [],
        "found_in_feed": feed.name_hash,
    }

    def save(feed_hash, status, label=target, **kw):
        _save(feed_hash, feed.user_hash, key, kind, label, status, evidence=evidence, **kw)

    try:
        option = resolve(kind, target, candidate["example_url"])
    except Exception as e:
        save(feed.name_hash, STATUS_ERROR, detail=f"resolving: {e}")
        return
    if option is None:
        save(feed.name_hash, STATUS_UNRESOLVABLE, detail="no feed, template or listing found")
        return
    label = option.suggested_source_name or target
    # A handle and a channel id name the same channel, and a site's feed can
    # live on another host: only once resolved is it clear what this is.
    # (Sites are left out: many unrelated feeds share one host.)
    resolved_keys = {
        k
        for k in _source_keys(
            {"url": option.feed_url, "template_parameters": option.template_parameters}
        )
        if not k.startswith(f"{KIND_DOMAIN}:")
    }
    if any(resolved_keys & keys for keys in covered_by_feed.values()):
        save(feed.name_hash, STATUS_UNRESOLVABLE, option=option, label=label,
             detail="already followed")
        return
    try:
        source = source_from_option(feed.user_hash, feed.name_hash, option, label)
        sample = fetch_sample(source)
    except (OptionError, Exception) as e:
        save(feed.name_hash, STATUS_ERROR, option=option, label=label, detail=f"sampling: {e}")
        return
    report.checked += 1
    if len(sample) < MIN_SAMPLE:
        save(
            feed.name_hash, STATUS_ERROR, option=option, label=label,
            detail=f"only {len(sample)} recent posts could be read",
        )
        return

    shares = {}
    for feed_hash, judge in judges.items():
        # a feed that already follows it doesn't compete for it
        if key in covered_by_feed.get(feed_hash, set()) and feed_hash != feed.name_hash:
            continue
        hits, n = judge.judge(sample)
        shares[feed_hash] = (hits / n, hits, n)

    here_share, here_hits, n = shares[feed.name_hash]
    best_hash = max(shares, key=lambda h: shares[h][0])
    best_share, best_hits, _ = shares[best_hash]

    if best_hash != feed.name_hash and best_share >= here_share + CROSS_FEED_MARGIN:
        save(
            feed.name_hash, STATUS_BETTER_ELSEWHERE, option=option, label=label,
            hits=here_hits, sample_size=n, better_feed_hash=best_hash,
        )
        if best_share >= MIN_SHARE and key not in covered_by_feed.get(best_hash, set()):
            existing = _existing(feed.user_hash, best_hash).get(key)
            if existing is None or existing["status"] not in FINAL_STATUSES:
                save(best_hash, STATUS_SUGGESTED, option=option, label=label,
                     hits=best_hits, sample_size=n)
                report.suggested += 1
        return

    status = STATUS_SUGGESTED if here_share >= MIN_SHARE else STATUS_NOT_A_FIT
    save(feed.name_hash, status, option=option, label=label, hits=here_hits, sample_size=n)
    if status == STATUS_SUGGESTED:
        report.suggested += 1


def _check_followed(
    judge: FeedJudge, feed: Feed, origin: dict, report: PassReport
) -> None:
    key = f"source:{origin['feed_hash']}:{origin['name_hash']}"
    sample = stored_sample(origin["feed_hash"], origin["name_hash"], feed.user_hash)
    evidence = {"followed_in_feed": origin["feed_hash"]}
    if len(sample) < MIN_SAMPLE:
        return  # nothing to judge yet; no row, so it's looked at again next pass
    report.checked += 1
    hits, n = judge.judge(sample)
    status = STATUS_SUGGESTED if hits / n >= MIN_SHARE else STATUS_NOT_A_FIT
    _save(
        feed.name_hash, feed.user_hash, key, KIND_FOLLOWED, origin["name"], status,
        origin=(origin["feed_hash"], origin["name_hash"]), evidence=evidence,
        hits=hits, sample_size=n,
    )
    if status == STATUS_SUGGESTED:
        report.suggested += 1


def suggest_for_user(user_hash: str, only_feed_hash: Optional[str] = None) -> PassReport:
    """One pass over an account's feeds (or just one of them)."""
    report = PassReport()
    feeds = Feed.read_all(user_hash=user_hash)
    judges: Dict[str, FeedJudge] = {}
    for feed in feeds:
        try:
            judge = build_judge(feed)
        except Exception as e:
            logging.exception(f"Building the suggestion judge for {feed.name} failed: {e}")
            judge = None
        if judge is not None:
            judges[feed.name_hash] = judge

    sources_by_feed = _feed_sources(user_hash)
    covered_by_feed = {
        feed_hash: set().union(*(_source_keys(s) for s in rows)) if rows else set()
        for feed_hash, rows in sources_by_feed.items()
    }
    all_covered = set().union(*covered_by_feed.values()) if covered_by_feed else set()
    urls_by_feed = {
        feed_hash: {s["url"] for s in rows} for feed_hash, rows in sources_by_feed.items()
    }

    for feed in feeds:
        if only_feed_hash and feed.name_hash != only_feed_hash:
            continue
        judge = judges.get(feed.name_hash)
        if judge is None:
            continue
        existing = _existing(user_hash, feed.name_hash)
        covered = covered_by_feed.get(feed.name_hash, set())

        def due(key):
            row = existing.get(key)
            return row is None or (row["status"] not in FINAL_STATUSES and not row["fresh"])

        # sources followed in other feeds: cheap, judged on what's stored
        followed = 0
        for origin_hash, rows in sources_by_feed.items():
            if origin_hash == feed.name_hash:
                continue
            for origin in rows:
                if followed >= FOLLOWED_CHECKS_PER_PASS:
                    break
                if origin["source_feed_hash"] or origin["paused_at"] or origin["kind"] == "manual":
                    continue
                key = f"source:{origin_hash}:{origin['name_hash']}"
                if origin["url"] in urls_by_feed.get(feed.name_hash, set()) or not due(key):
                    continue
                if _source_keys(origin) & covered:
                    continue
                followed += 1
                try:
                    _check_followed(judge, feed, {**origin, "feed_hash": origin_hash}, report)
                except Exception as e:
                    logging.warning(f"Judging followed source {origin['name']} failed: {e}")

        # mentions in upvoted articles: each costs a fetch, so few per pass
        factors = _kind_factors(user_hash, feed.name_hash)
        # A place already followed in any feed is left to the followed-source
        # check above, so the same source is never suggested twice over.
        candidates = [
            c for c in mention_candidates(feed)
            if c["key"] not in all_covered and due(c["key"])
        ]
        candidates.sort(key=lambda c: c["weight"] * factors.get(c["kind"], 0.5), reverse=True)
        for candidate in candidates[:MENTION_CHECKS_PER_PASS]:
            try:
                _check_mention(judges, feed, candidate, covered_by_feed, report)
            except Exception as e:
                logging.exception(f"Checking suggestion {candidate['key']} failed: {e}")
    return report


# ---------- running it ----------

_running: set = set()
_running_lock = threading.Lock()


def is_running(user_hash: str) -> bool:
    with _running_lock:
        return user_hash in _running


def run_suggestions(user_hash: str, only_feed_hash: Optional[str] = None) -> Optional[PassReport]:
    """Run a pass unless one is already running for this account."""
    with _running_lock:
        if user_hash in _running:
            return None
        _running.add(user_hash)
    try:
        report = suggest_for_user(user_hash, only_feed_hash)
        logging.info(
            f"Source suggestions: checked {report.checked}, suggested {report.suggested}"
        )
        return report
    finally:
        with _running_lock:
            _running.discard(user_hash)


def source_suggestions_job() -> None:
    """The nightly pass over every account."""
    with get_db_con() as cur:
        cur.execute("SELECT name_hash FROM users")
        users = [r["name_hash"] for r in cur.fetchall()]
    for user_hash in users:
        try:
            run_suggestions(user_hash)
        except Exception as e:
            logging.exception(f"Source suggestions failed for an account: {e}")


# ---------- reading and answering ----------


def shown_suggestions(user_hash: str, feed_hash: str) -> List[dict]:
    with get_db_con() as cur:
        cur.execute(
            "SELECT s.*, f.name AS origin_feed_name, ff.name AS found_in_feed_name "
            "FROM source_suggestions s "
            "LEFT JOIN feeds f ON f.user_hash = s.user_hash AND f.name_hash = s.origin_feed_hash "
            "LEFT JOIN feeds ff ON ff.user_hash = s.user_hash "
            " AND ff.name_hash = s.evidence->>'found_in_feed' "
            "WHERE s.user_hash = %s AND s.feed_hash = %s AND s.status = 'suggested' "
            "ORDER BY s.sample_hits::float / NULLIF(s.sample_size, 0) DESC NULLS LAST, "
            " s.checked_at DESC",
            (user_hash, feed_hash),
        )
        return [dict(r) for r in cur.fetchall()]


def read_suggestion(user_hash: str, feed_hash: str, candidate_key: str) -> Optional[dict]:
    with get_db_con() as cur:
        cur.execute(
            "SELECT * FROM source_suggestions "
            "WHERE user_hash = %s AND feed_hash = %s AND candidate_key = %s",
            (user_hash, feed_hash, candidate_key),
        )
        row = cur.fetchone()
    return dict(row) if row else None


def decide(user_hash: str, feed_hash: str, candidate_key: str, status: str) -> None:
    with get_db_con() as cur:
        cur.execute(
            "UPDATE source_suggestions SET status = %s, decided_at = NOW() "
            "WHERE user_hash = %s AND feed_hash = %s AND candidate_key = %s",
            (status, user_hash, feed_hash, candidate_key),
        )
