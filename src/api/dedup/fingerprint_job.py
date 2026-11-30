"""The pass that fingerprints recent articles' pictures.

Every article stored in the last ``IMAGE_FINGERPRINT_DAYS`` that shows a
picture gets one look: the picture is fetched with the same fetcher the image
embedding uses, fingerprinted (``dedup.fingerprint``), and the result written
to the article. A picture that cannot be fetched is retried on the next few
passes and then left alone, because an article with no fingerprint is simply
never matched on its picture, which is the cheap mistake.

Writing a fingerprint also queues the article for another duplicate check.
The similarity pass usually examines an article before this pass has reached
its picture, finds nothing, and records it as unique, so without the nudge a
repost would wait days for the re-sweep to notice it.

The window is what keeps this cheap. Duplicates are only ever looked for
between articles published within ``DUPLICATE_WINDOW_DAYS`` of each other, and
the duplicate picker offers ``DUPLICATE_PICKER_DAYS``, so a picture older than
both is never compared with anything and is not worth a download.
"""

import logging
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional

from config import config
from db.base import get_db_con
from db.item import ImageEmbedError, embeddable_image_url, fetch_image_base64
from db.task_run import KIND_IMAGE_FINGERPRINT, task_run

from .fingerprint import Fingerprint, fingerprint_base64

_CANDIDATES_SQL = """
SELECT url_hash, url, image_url, content
FROM items
WHERE image_hash_at IS NULL
  AND created_at >= NOW() - make_interval(days => %(days)s)
  AND (image_url IS NOT NULL OR content ILIKE '%%<img%%')
  AND image_gone_at IS NULL
ORDER BY image_hash_attempts ASC, created_at DESC
LIMIT %(limit)s
"""

# Written only while the article still shows the picture the fingerprint was
# taken from. A re-scrape can swap the picture while this pass is fetching the
# old one, and a fingerprint of a picture the article no longer shows would
# match it against the wrong reposts.
_STILL_SHOWS = (
    " AND image_url IS NOT DISTINCT FROM %(image_url)s"
    " AND content IS NOT DISTINCT FROM %(content)s"
)


def fingerprint_candidates(limit: int) -> list:
    with get_db_con() as cur:
        cur.execute(
            _CANDIDATES_SQL,
            {"days": config.get_int("IMAGE_FINGERPRINT_DAYS"), "limit": limit},
        )
        return [dict(row) for row in cur.fetchall()]


def save_fingerprint(row: dict, fingerprint: Optional[Fingerprint]) -> bool:
    """Record what this article's picture looks like, or that it has no usable
    fingerprint, and queue the article for another duplicate check.

    Returns whether the write landed (see ``_STILL_SHOWS``).
    """
    with get_db_con() as cur:
        cur.execute(
            "UPDATE items SET image_hash = %(hash)s, image_width = %(width)s, "
            "image_height = %(height)s, image_hash_at = NOW(), "
            "image_hash_attempts = 0 "
            "WHERE url_hash = %(url_hash)s" + _STILL_SHOWS,
            {
                "hash": fingerprint.hash if fingerprint else None,
                "width": fingerprint.width if fingerprint else None,
                "height": fingerprint.height if fingerprint else None,
                "url_hash": row["url_hash"],
                "image_url": row["image_url"],
                "content": row["content"],
            },
        )
        landed = cur.rowcount > 0
        if landed and fingerprint is not None:
            # To the front of the re-sweep queue, for every account that holds
            # it and found it unique before its picture could be compared.
            cur.execute(
                "UPDATE item_duplicates SET checked_at = '-infinity' "
                "WHERE item_url_hash = %s AND group_hash IS NULL",
                (row["url_hash"],),
            )
    return landed


def record_fingerprint_failure(row: dict) -> None:
    """Count a failed fetch. After ``IMAGE_FINGERPRINT_MAX_ATTEMPTS`` the
    article is marked as looked at, with no fingerprint, and leaves the queue.
    """
    with get_db_con() as cur:
        cur.execute(
            "UPDATE items SET image_hash_attempts = image_hash_attempts + 1, "
            "image_hash_at = CASE WHEN image_hash_attempts + 1 >= %(max)s "
            "  THEN NOW() ELSE NULL END "
            "WHERE url_hash = %(url_hash)s" + _STILL_SHOWS,
            {
                "max": config.get_int("IMAGE_FINGERPRINT_MAX_ATTEMPTS"),
                "url_hash": row["url_hash"],
                "image_url": row["image_url"],
                "content": row["content"],
            },
        )


def clear_fingerprint(url_hash: str) -> None:
    """Forget an article's fingerprint, because its picture changed.

    Called by a re-scrape that finds a different picture. The article goes
    back in the queue and is fingerprinted afresh.
    """
    with get_db_con() as cur:
        cur.execute(
            "UPDATE items SET image_hash = NULL, image_width = NULL, "
            "image_height = NULL, image_hash_at = NULL, image_hash_attempts = 0 "
            "WHERE url_hash = %s",
            (url_hash,),
        )


def _fingerprint_one(row: dict) -> tuple:
    """Fetch and fingerprint one article's picture.

    Returns ``(fetched, fingerprint_or_None, error_or_None)``. Runs on a worker
    thread with no database connection of its own, like the image embedding
    backfill, so a wide fan-out cannot drain the pool.
    """
    try:
        image_url = embeddable_image_url(row["image_url"], row["content"], row["url"])
        if not image_url:
            # "<img" somewhere in the content with no usable src: nothing to
            # fetch, and nothing will change that, so it counts as looked at.
            return True, None, None
        return True, fingerprint_base64(fetch_image_base64(image_url)), None
    except ImageEmbedError as e:
        return False, None, str(e)
    except Exception as e:
        return False, None, f"{type(e).__name__}: {e}"


def fingerprint_images_job() -> None:
    """Fingerprint the pictures of recent articles that have none yet."""
    rows = fingerprint_candidates(config.get_int("IMAGE_FINGERPRINT_BATCH_SIZE"))
    if not rows:
        return

    concurrency = max(1, config.get_int("IMAGE_FINGERPRINT_CONCURRENCY"))
    printed = 0
    blank = 0
    failed = 0
    reasons: Counter = Counter()
    with task_run(KIND_IMAGE_FINGERPRINT) as run:
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = {pool.submit(_fingerprint_one, row): row for row in rows}
            for future in as_completed(futures):
                row = futures[future]
                fetched, fingerprint, error = future.result()
                try:
                    if fetched:
                        save_fingerprint(row, fingerprint)
                        if fingerprint is None:
                            blank += 1
                        else:
                            printed += 1
                    else:
                        record_fingerprint_failure(row)
                        failed += 1
                        reasons[error.rsplit("(", 1)[-1].rstrip(")").strip()] += 1
                except Exception as e:
                    logging.error(
                        f"Saving the fingerprint of {row['url_hash'][:12]} failed: {e}"
                    )
        run.detail = (
            f"{printed} fingerprinted, {blank} with no usable picture, "
            f"{failed} failed"
            + (
                " (" + ", ".join(f"{n}x {r}" for r, n in reasons.most_common(3)) + ")"
                if reasons
                else ""
            )
        )
        detail = run.detail
    logging.info(f"Image fingerprints: {detail}")
