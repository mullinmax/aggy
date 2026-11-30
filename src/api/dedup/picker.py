"""The candidates for "which article is this a copy of?", for a manual merge.

Detection only collapses what it is sure about, so some copies get through,
and the person reading is the one who notices: "I have seen this before". At
that moment they know the article in front of them and not much else, and the
other copy may be in another feed, already read, or a week old. This answers
with the handful of articles most likely to be that other copy, each with the
reason it is on the list, so picking the right one is a glance rather than a
search.

Three measurements feed the list, because each catches what the others miss:

  * **the picture** (``dedup.fingerprint``): the same image posted twice. The
    list allows a looser distance than detection does, since a person is
    making the final call here.
  * **the text**: the article's neighbours in the similarity graph, in every
    feed of the account.
  * **the title**: a fuzzy word overlap, which needs no embedding and so also
    works on articles the similarity pass has not reached yet.

Scope is the whole account, read or unread, within ``DUPLICATE_PICKER_DAYS``
of the article either way. Per account for the reason V21 gives; across feeds
and read state because the copy someone remembers is usually one they already
read.
"""

from datetime import timedelta
from typing import Dict, List, Optional

from rapidfuzz import fuzz

from config import config
from db.base import get_db_con
from db.item import embeddable_image_url
from neighbors.graph import neighbor_similarities

from .detect import is_post_sized

# A person makes the last call here, so the picture is allowed to differ by
# more than detection allows (DUPLICATE_IMAGE_MAX_DISTANCE): a crop or an
# added caption moves more bits than a re-encode does.
_PICKER_PICTURE_DISTANCE = 16
# Below these the measurement is noise rather than a reason, and leaving the
# entry off is better than listing it with a reason that does not convince.
_MIN_TEXT_SIMILARITY = 0.75
_MIN_TITLE_SCORE = 60
# Each extra measurement that agrees nudges a candidate up, so a pair where the
# picture and the title both match outranks one that only shares a picture.
_AGREEMENT_BONUS = 0.05

REASON_SAME_PICTURE = "same_picture"
REASON_SIMILAR_PICTURE = "similar_picture"
REASON_SIMILAR_TEXT = "similar_text"
REASON_SIMILAR_TITLE = "similar_title"


def _subject(cur, user_hash: str, url_hash: str) -> Optional[dict]:
    cur.execute(
        "SELECT i.url_hash, i.title, i.image_hash, i.image_width, i.image_height, "
        "COALESCE(i.date_published, i.created_at) AS published, d.group_hash "
        "FROM items i "
        "LEFT JOIN item_duplicates d ON d.user_hash = %s AND d.item_url_hash = i.url_hash "
        "WHERE i.url_hash = %s "
        "AND EXISTS (SELECT 1 FROM feed_items f WHERE f.user_hash = %s "
        " AND f.item_url_hash = i.url_hash)",
        (user_hash, url_hash, user_hash),
    )
    return cur.fetchone()


# Every article of the account inside the window, with what the title and
# picture measurements need. One row per article however many feeds hold it.
_POOL_SQL = """
SELECT i.url_hash, i.title, i.image_hash, i.image_width, i.image_height
FROM items i
WHERE i.url_hash <> %(url_hash)s
  AND (%(start)s::timestamptz IS NULL
       OR COALESCE(i.date_published, i.created_at) BETWEEN %(start)s AND %(end)s)
  AND EXISTS (SELECT 1 FROM feed_items f
              WHERE f.user_hash = %(user_hash)s AND f.item_url_hash = i.url_hash)
"""


def _picture_distance(left: int, right: int) -> int:
    return bin((left ^ right) & ((1 << 64) - 1)).count("1")


def _describe(cur, user_hash: str, url_hashes: List[str]) -> Dict[str, dict]:
    """What the picker shows for each candidate: enough to recognise it."""
    if not url_hashes:
        return {}
    cur.execute(
        "SELECT i.url_hash, i.url, i.title, i.image_url, i.content, i.media, "
        "i.date_published, "
        "COALESCE(i.date_published, i.created_at) AS published, "
        "d.group_hash, ("
        " SELECT COUNT(*) FROM item_duplicates m WHERE m.user_hash = %(user)s"
        "  AND m.group_hash = d.group_hash) AS group_size, ("
        " SELECT s.name FROM source_items si JOIN sources s"
        "  ON s.user_hash = si.user_hash AND s.feed_hash = si.feed_hash"
        "  AND s.name_hash = si.source_hash"
        " WHERE si.user_hash = %(user)s AND si.item_url_hash = i.url_hash"
        " LIMIT 1) AS source_name, ("
        " SELECT fd.name FROM feed_items fi JOIN feeds fd"
        "  ON fd.user_hash = fi.user_hash AND fd.name_hash = fi.feed_hash"
        " WHERE fi.user_hash = %(user)s AND fi.item_url_hash = i.url_hash"
        " ORDER BY fd.name LIMIT 1) AS feed_name, "
        "EXISTS (SELECT 1 FROM item_states st WHERE st.user_hash = %(user)s"
        " AND st.item_url_hash = i.url_hash AND st.is_read) AS is_read "
        "FROM items i "
        "LEFT JOIN item_duplicates d ON d.user_hash = %(user)s"
        " AND d.item_url_hash = i.url_hash "
        "WHERE i.url_hash = ANY(%(hashes)s)",
        {"user": user_hash, "hashes": list(url_hashes)},
    )
    out = {}
    for row in cur.fetchall():
        row = dict(row)
        row["thumbnail_url"] = _thumbnail(row)
        row.pop("content", None)
        row.pop("media", None)
        out[row["url_hash"]] = row
    return out


def _thumbnail(row: dict) -> Optional[str]:
    """The picture to show for a candidate, so it can be recognised at a
    glance. The stored image_url alone is empty for many reddit posts, whose
    picture lives in the body or in a media attachment, so those are tried
    too, in the same order the feed card uses."""
    picture = embeddable_image_url(row.get("image_url"), row.get("content"), row.get("url"))
    if picture:
        return picture
    for entry in row.get("media") or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("poster"):
            return entry["poster"]
        if entry.get("type") in ("image", "gif") and entry.get("url"):
            return entry["url"]
    return None


def duplicate_candidates(
    user_hash: str, url_hash: str, limit: int = 8, any_time: bool = False
) -> List[dict]:
    """The articles most likely to be another copy of this one, best first.

    Each entry is the article's description (see ``_describe``) plus
    ``score`` (0 to 1, for ordering) and ``reasons``: a list of
    ``{"kind": ..., "value": ...}`` naming every measurement that put it on the
    list, so the page can say why. Articles already in this one's duplicate
    group are left out, since they are merged already.

    ``any_time`` drops the ``DUPLICATE_PICKER_DAYS`` window, for the copy you
    saw longer ago than that. Pictures are only fingerprinted for the last
    ``IMAGE_FINGERPRINT_DAYS``, so further back the list rests on text and
    titles.

    An empty list is a normal answer: the article may simply be unique.
    Returns None when the account does not hold the article at all.
    """
    days = config.get_int("DUPLICATE_PICKER_DAYS")
    with get_db_con() as cur:
        subject = _subject(cur, user_hash, url_hash)
        if subject is None:
            return None
        published = subject["published"]
        cur.execute(
            _POOL_SQL,
            {
                "url_hash": url_hash,
                "user_hash": user_hash,
                "start": None if any_time else published - timedelta(days=days),
                "end": None if any_time else published + timedelta(days=days),
            },
        )
        pool = {row["url_hash"]: row for row in cur.fetchall()}
        text = [
            (other, sim)
            for other, sim in neighbor_similarities(cur, user_hash, url_hash)
            if sim >= _MIN_TEXT_SIMILARITY and other in pool
        ]

        reasons: Dict[str, list] = {}
        scores: Dict[str, list] = {}

        def note(other, kind, value, score):
            reasons.setdefault(other, []).append({"kind": kind, "value": value})
            scores.setdefault(other, []).append(score)

        if subject["image_hash"] is not None and is_post_sized(subject):
            exact = config.get_int("DUPLICATE_IMAGE_MAX_DISTANCE")
            for other, row in pool.items():
                if row["image_hash"] is None or not is_post_sized(row):
                    continue
                distance = _picture_distance(subject["image_hash"], row["image_hash"])
                if distance > _PICKER_PICTURE_DISTANCE:
                    continue
                kind = REASON_SAME_PICTURE if distance <= exact else REASON_SIMILAR_PICTURE
                note(other, kind, round(1 - distance / 64, 3), 1 - distance / 64)

        for other, sim in text:
            note(other, REASON_SIMILAR_TEXT, round(sim, 3), sim)

        title = subject["title"] or ""
        if title.strip():
            for other, row in pool.items():
                if not row["title"]:
                    continue
                ratio = fuzz.token_sort_ratio(title, row["title"])
                if ratio >= _MIN_TITLE_SCORE:
                    # Weighted under the other two: a shared headline is good
                    # evidence, but two posts can share a stock title like
                    # "Look at this" without sharing anything else.
                    note(other, REASON_SIMILAR_TITLE, round(ratio / 100, 3), 0.9 * ratio / 100)

        own_group = subject["group_hash"]
        ranked = sorted(
            (
                (max(s) + _AGREEMENT_BONUS * (len(s) - 1), other)
                for other, s in scores.items()
            ),
            reverse=True,
        )
        described = _describe(cur, user_hash, [other for _, other in ranked[: limit * 2]])

    out = []
    for score, other in ranked:
        row = described.get(other)
        if row is None:
            continue
        if own_group is not None and row["group_hash"] == own_group:
            continue
        out.append(
            dict(
                row,
                score=round(min(score, 1.0), 3),
                reasons=sorted(reasons[other], key=lambda r: -r["value"]),
            )
        )
        if len(out) >= limit:
            break
    return out


def holds_items(user_hash: str, url_hashes) -> bool:
    """Whether this account holds every one of these articles, in any feed."""
    wanted = set(h for h in url_hashes if h)
    if not wanted:
        return False
    with get_db_con() as cur:
        cur.execute(
            "SELECT COUNT(DISTINCT item_url_hash) AS n FROM feed_items "
            "WHERE user_hash = %s AND item_url_hash = ANY(%s)",
            (user_hash, list(wanted)),
        )
        return cur.fetchone()["n"] == len(wanted)
