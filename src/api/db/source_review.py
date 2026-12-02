"""Sources worth reconsidering: the "Consider removing" list.

A feed collects sources over time, and some stop earning their place. Three
kinds are worth pointing out, each from data aggy already keeps:

- **quiet**: nothing new published for far longer than this source's own
  normal gap between posts. See "How quiet is judged" below.
- **broken**: every check in the last few days has failed, from the ingest
  attempt history (``source_attempt``). A skip by the circuit breaker is not
  counted as a failure on its own, but neither does it count as a success.
- **downvoted**: enough votes on its articles in this feed, and most of them
  are downvotes.

The review only suggests; the person decides. Their answers are "stop
checking" (``Source.set_paused``), remove the source and keep its articles
(the ordinary delete), remove it with the articles only it brought in
(``remove_source_articles`` then the delete), or "keep it" (``snooze``).

How quiet is judged
-------------------
Sources post at very different rates: a news site every hour, a hobby blog
twice a year. A fixed cutoff calls the hobby blog dead while it is just slow,
so each source is measured against its own history instead.

The gaps between its most recent posts (up to ``RHYTHM_POSTS`` of them, by
publish date, or the day aggy first saw an article that had none) give a mean
and a standard deviation. The source is quiet once the current silence passes
the largest of:

- ``QUIET_GAP_MULTIPLE`` times its mean gap;
- its mean gap plus ``QUIET_SD_MULTIPLE`` standard deviations, so a source
  that posts in bursts with long pauses between them gets more room;
- ``QUIET_MIN_DAYS``, so a daily source missing a week is not called dead.

and is capped at ``QUIET_MAX_DAYS``, so one very long hiatus in the history
cannot push the bar out of reach for good. The bar is set high on purpose:
a quiet source costs one cheap check per interval, and removing a slow but
living source loses what it would have posted.

With fewer than ``RHYTHM_MIN_GAPS`` gaps the numbers mean little, so the bar is
the larger of ``QUIET_DAYS`` and the gap multiple of whatever mean there is.

Silence is only counted up to the last check that worked. A source whose
recent checks all failed, or were skipped by the circuit breaker, has not
shown that it stopped posting, only that aggy could not see (the "broken"
reason covers that), so it is not judged quiet. Without any attempt history,
the source's last ingest status stands in.

Feed sources (mirrors of another feed) and saved-link sources are never
reviewed: neither is fetched, so neither can go quiet or break, and a vote on
a mirrored article is a vote on the other feed's source.
"""

import math
from typing import List, Optional

from .base import get_db_con
from .source import Source

# Quiet, judged against the source's own posting rhythm (see module docs).
QUIET_GAP_MULTIPLE = 4
QUIET_SD_MULTIPLE = 4
QUIET_MIN_DAYS = 30
QUIET_MAX_DAYS = 730
# How many recent posts the rhythm is taken from, and how many gaps between
# them it takes before the rhythm is trusted.
RHYTHM_POSTS = 60
RHYTHM_MIN_GAPS = 5
# The bar for a source with too little history, and for one with none.
QUIET_DAYS = 90
# The window the broken check looks at, and how many failures inside it it
# takes, so one bad night is not enough.
BROKEN_DAYS = 7
BROKEN_MIN_ERRORS = 3
# The downvoted check needs enough votes to mean something.
DOWNVOTED_MIN_VOTES = 8
DOWNVOTED_SHARE = 0.75
# "Keep it" hides a source from the review for this long.
SNOOZE_DAYS = 90

REASON_QUIET = "quiet"
REASON_BROKEN = "broken"
REASON_DOWNVOTED = "downvoted"

# Kinds that are never fetched on a schedule (saved links).
_UNREVIEWED_KINDS = ["manual"]

_REVIEW_SQL = """
SELECT s.name, s.name_hash, s.url, s.kind, s.color, s.created_at,
       s.last_ingested_at, s.last_ingest_error,
       items.item_count,
       FLOOR(EXTRACT(EPOCH FROM NOW() - s.created_at) / 86400)::int AS age_days,
       EXTRACT(EPOCH FROM COALESCE(checks.last_ok_at, NOW()) - items.newest_at)
         / 86400.0 AS quiet_days,
       EXTRACT(EPOCH FROM COALESCE(checks.last_ok_at, NOW()) - s.created_at)
         / 86400.0 AS watched_days,
       checks.last_ok_at, checks.attempt_count,
       rhythm.gap_count, rhythm.gap_mean_days, rhythm.gap_sd_days,
       rhythm.gap_median_days,
       attempts.ok_count, attempts.error_count, attempts.last_error,
       votes.up_count, votes.down_count
FROM sources s
CROSS JOIN LATERAL (
    SELECT COUNT(*) AS item_count,
           MAX(COALESCE(i.date_published, si.added_at)) AS newest_at
    FROM source_items si
    JOIN items i ON i.url_hash = si.item_url_hash
    WHERE si.user_hash = s.user_hash AND si.feed_hash = s.feed_hash
      AND si.source_hash = s.name_hash
) items
CROSS JOIN LATERAL (
    -- the gaps between the most recent posts; posts stamped within the same
    -- minute (a batch saved together, with no publish date) count as one
    SELECT COUNT(gap) AS gap_count,
           AVG(gap) AS gap_mean_days,
           STDDEV_SAMP(gap) AS gap_sd_days,
           PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY gap) AS gap_median_days
    FROM (
        SELECT EXTRACT(EPOCH FROM posted - LAG(posted) OVER (ORDER BY posted))
                 / 86400.0 AS gap
        FROM (
            SELECT DISTINCT date_trunc('minute',
                       COALESCE(i.date_published, si.added_at)) AS posted
            FROM source_items si
            JOIN items i ON i.url_hash = si.item_url_hash
            WHERE si.user_hash = s.user_hash AND si.feed_hash = s.feed_hash
              AND si.source_hash = s.name_hash
            ORDER BY posted DESC
            LIMIT %(rhythm_posts)s
        ) recent
    ) gaps
) rhythm
CROSS JOIN LATERAL (
    -- the last check that worked, across the whole attempt history kept
    SELECT MAX(a.attempted_at) FILTER (WHERE a.outcome = 'ok') AS last_ok_at,
           COUNT(*) AS attempt_count
    FROM source_ingest_attempts a
    WHERE a.user_hash = s.user_hash AND a.feed_hash = s.feed_hash
      AND a.source_hash = s.name_hash
) checks
CROSS JOIN LATERAL (
    SELECT COUNT(*) FILTER (WHERE a.outcome = 'ok') AS ok_count,
           COUNT(*) FILTER (WHERE a.outcome = 'error') AS error_count,
           (ARRAY_AGG(a.error ORDER BY a.attempted_at DESC)
              FILTER (WHERE a.outcome = 'error'))[1] AS last_error
    FROM source_ingest_attempts a
    WHERE a.user_hash = s.user_hash AND a.feed_hash = s.feed_hash
      AND a.source_hash = s.name_hash
      AND a.attempted_at > NOW() - make_interval(days => %(broken_days)s)
) attempts
CROSS JOIN LATERAL (
    SELECT COUNT(*) FILTER (WHERE v.score > 0) AS up_count,
           COUNT(*) FILTER (WHERE v.score < 0) AS down_count
    FROM source_items si
    JOIN user_item_votes v ON v.user_hash = si.user_hash
     AND v.item_url_hash = si.item_url_hash
    WHERE si.user_hash = s.user_hash AND si.feed_hash = s.feed_hash
      AND si.source_hash = s.name_hash
) votes
WHERE s.user_hash = %(user_hash)s AND s.feed_hash = %(feed_hash)s
  AND s.source_feed_hash IS NULL
  AND s.paused_at IS NULL
  AND s.kind <> ALL(%(unreviewed)s)
  AND (s.review_snoozed_until IS NULL OR s.review_snoozed_until <= NOW())
ORDER BY s.name
"""


def quiet_threshold_days(
    gap_count: int, gap_mean: Optional[float], gap_sd: Optional[float]
) -> float:
    """How many days of silence it takes before this source counts as quiet."""
    if gap_count < RHYTHM_MIN_GAPS or gap_mean is None:
        bar = QUIET_DAYS
        if gap_mean is not None:
            bar = max(bar, QUIET_GAP_MULTIPLE * gap_mean)
        return min(bar, QUIET_MAX_DAYS)
    bar = max(
        QUIET_MIN_DAYS,
        QUIET_GAP_MULTIPLE * gap_mean,
        gap_mean + QUIET_SD_MULTIPLE * (gap_sd or 0.0),
    )
    return min(bar, QUIET_MAX_DAYS)


def _describe_gap(days: float) -> str:
    """A typical gap in words, for "it usually posts ..."."""
    if days < 1:
        per_day = max(2, round(1 / max(days, 1 / 1440)))
        if per_day > 24:
            return "many times a day"
        return f"about {per_day} times a day"
    whole = round(days)
    if whole <= 1:
        return "about once a day"
    if whole < 14:
        return f"about every {whole} days"
    if whole < 60:
        return f"about every {round(days / 7)} weeks"
    return f"about every {round(days / 30)} months"


def _can_judge_quiet(row: dict) -> bool:
    """Whether aggy has actually been able to look at this source lately.

    A run of failed or skipped checks is not evidence of silence.
    """
    if row["attempt_count"]:
        return row["last_ok_at"] is not None
    # no attempt history kept: fall back to how the last ingest went
    return row["last_ingest_error"] is None


def _quiet_reason(row: dict) -> Optional[dict]:
    # A source added recently is not judged yet, so one added from an archive
    # page is not flagged the day it arrives.
    if row["age_days"] < QUIET_MIN_DAYS or not _can_judge_quiet(row):
        return None

    quiet_days = row["quiet_days"]
    if quiet_days is None:
        # nothing has ever come in
        watched = row["watched_days"]
        if watched is None or watched < QUIET_DAYS:
            return None
        return {
            "kind": REASON_QUIET,
            "summary": "Nothing has come in since it was added "
            f"{row['age_days']} days ago.",
        }

    gap_count = row["gap_count"] or 0
    gap_mean = row["gap_mean_days"]
    gap_sd = row["gap_sd_days"]
    bar = quiet_threshold_days(
        gap_count,
        float(gap_mean) if gap_mean is not None else None,
        float(gap_sd) if gap_sd is not None else None,
    )
    if quiet_days < bar:
        return None

    summary = f"Nothing new published in {math.floor(quiet_days)} days"
    median = row["gap_median_days"]
    if gap_count >= RHYTHM_MIN_GAPS and median is not None:
        summary += f", and it usually posts {_describe_gap(float(median))}."
    else:
        summary += "."
    return {"kind": REASON_QUIET, "summary": summary}


def _reasons(row: dict) -> List[dict]:
    reasons = []

    quiet = _quiet_reason(row)
    if quiet:
        reasons.append(quiet)

    if row["ok_count"] == 0 and row["error_count"] >= BROKEN_MIN_ERRORS:
        error = row["last_error"] or row["last_ingest_error"]
        summary = f"Every check in the last {BROKEN_DAYS} days failed"
        summary += f": {error}" if error else "."
        reasons.append({"kind": REASON_BROKEN, "summary": summary})

    up, down = row["up_count"], row["down_count"]
    voted = up + down
    if voted >= DOWNVOTED_MIN_VOTES and down / voted >= DOWNVOTED_SHARE:
        reasons.append(
            {
                "kind": REASON_DOWNVOTED,
                "summary": f"You downvoted {down} of the {voted} articles "
                "you voted on from it.",
            }
        )
    return reasons


def review_feed_sources(user_hash: str, feed_hash: str) -> List[dict]:
    """The feed's sources that look worth removing, each with its reasons.

    One query for the whole feed: the per-source numbers are aggregates over
    rows that are indexed by source, so this stays cheap on a feed with many
    sources and thousands of articles.
    """
    with get_db_con() as cur:
        cur.execute(
            _REVIEW_SQL,
            {
                "user_hash": user_hash,
                "feed_hash": feed_hash,
                "broken_days": BROKEN_DAYS,
                "rhythm_posts": RHYTHM_POSTS,
                "unreviewed": _UNREVIEWED_KINDS,
            },
        )
        rows = cur.fetchall()
    flagged = []
    for row in rows:
        reasons = _reasons(row)
        if reasons:
            flagged.append({**row, "reasons": reasons})
    return flagged


def snooze(source: Source, days: int = SNOOZE_DAYS) -> None:
    """The "Keep it" answer: leave this source out of the review for a while."""
    with get_db_con() as cur:
        cur.execute(
            "UPDATE sources SET review_snoozed_until = NOW() + make_interval(days => %s) "
            "WHERE user_hash = %s AND feed_hash = %s AND name_hash = %s",
            (days, source.user_hash, source.feed_hash, source.name_hash),
        )


def remove_source_articles(source: Source) -> int:
    """Take the articles only this source brought in out of its feed.

    Kept, because they are not this source's alone to take away:
    - articles another source in the same feed also carries;
    - articles the person voted on, anywhere (votes are shared across feeds,
      and they are what trains this feed's model);
    - articles saved to one of their lists.

    The stored article itself is left in ``items``: another feed or account
    may carry it. Articles that linked to a removed one in the related-articles
    graph are marked for relinking, since their edge to it goes with it.

    Returns how many articles were removed. Call before deleting the source,
    whose ``source_items`` rows are what says which articles it brought.
    """
    params = {
        "user_hash": source.user_hash,
        "feed_hash": source.feed_hash,
        "source_hash": source.name_hash,
    }
    with get_db_con() as cur:
        cur.execute(
            "CREATE TEMP TABLE _removed_items "
            "(item_url_hash TEXT PRIMARY KEY) ON COMMIT DROP"
        )
        cur.execute(
            "INSERT INTO _removed_items (item_url_hash) "
            "SELECT si.item_url_hash FROM source_items si "
            "WHERE si.user_hash = %(user_hash)s AND si.feed_hash = %(feed_hash)s "
            " AND si.source_hash = %(source_hash)s "
            " AND NOT EXISTS (SELECT 1 FROM source_items other "
            "  WHERE other.user_hash = si.user_hash AND other.feed_hash = si.feed_hash "
            "   AND other.item_url_hash = si.item_url_hash "
            "   AND other.source_hash <> si.source_hash) "
            " AND NOT EXISTS (SELECT 1 FROM user_item_votes v "
            "  WHERE v.user_hash = si.user_hash AND v.item_url_hash = si.item_url_hash) "
            " AND NOT EXISTS (SELECT 1 FROM list_items li "
            "  WHERE li.user_hash = si.user_hash AND li.item_url_hash = si.item_url_hash) "
            "ON CONFLICT DO NOTHING",
            params,
        )
        # whatever pointed at a removed article needs new neighbours
        cur.execute(
            "UPDATE feed_items fi SET neighbors_stale = TRUE "
            "FROM item_neighbors n "
            "JOIN _removed_items r ON r.item_url_hash = n.neighbor_url_hash "
            "WHERE n.user_hash = %(user_hash)s AND n.feed_hash = %(feed_hash)s "
            " AND fi.user_hash = n.user_hash AND fi.feed_hash = n.feed_hash "
            " AND fi.item_url_hash = n.item_url_hash",
            params,
        )
        cur.execute(
            "DELETE FROM item_states st USING _removed_items r "
            "WHERE st.user_hash = %(user_hash)s AND st.feed_hash = %(feed_hash)s "
            " AND st.item_url_hash = r.item_url_hash",
            params,
        )
        cur.execute(
            "DELETE FROM feed_items fi USING _removed_items r "
            "WHERE fi.user_hash = %(user_hash)s AND fi.feed_hash = %(feed_hash)s "
            " AND fi.item_url_hash = r.item_url_hash",
            params,
        )
        return cur.rowcount
