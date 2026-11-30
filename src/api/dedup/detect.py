"""Find the duplicate group an item belongs to, and keep the table current.

Matching is **per account**. Two users holding the same article are never
compared against each other, and every group contains only items one account
holds. That boundary is deliberate: a shared group would let one account's data
change another's feed (a widely-held article would fill DUPLICATE_MAX_GROUP
with strangers' copies, and your own two copies would stop being grouped), and
the text and image signals still to come compare article *content*, which is
exactly the comparison that must not cross accounts.

Examining an article is the second half of the similarity pass in
``neighbors.graph``: an article is placed in the graph, and then asked whether
what the walk found next to it is the same story. Nothing here schedules
itself -- there is one pass, because one of the two signals is a reading of the
graph the pass has just built.

Which member of a group is *shown* is then a per-feed decision made at query
time, because the prediction it is decided by lives on ``feed_items`` -- see
``Feed.query_items_with_sources``.

Two signals build a group. The canonical URL is the certain one: two items
whose URLs reduce to the same string are the same article. The text embedding
is the interesting one -- it catches the story the second outlet rewrote, which
shares no URL with the first -- and it is found by walking the nearest-neighbour
graph (``neighbors.graph``) rather than by comparing the new article against
every article the account holds. The walk is approximate, so the similarity
required to collapse two articles is high enough that missing the true nearest
neighbour by a little does not change the answer.

Groups are a star, not a transitive closure. Each group has one representative
and a new item joins only if it matches *that*, never merely some member.
A~B and B~C does not make A~C, and taking the closure is exactly how a
400-item mega-group happens. ``DUPLICATE_MAX_GROUP`` is a second backstop
behind that; an item that would overflow a group is simply left ungrouped,
because an uncollapsed duplicate is a much cheaper mistake than a wrong
collapse.

The representative is only the anchor that makes a group exist -- it is the
member that was published first, and carries no other meaning. The member the
feed actually shows is whichever the current model scores highest, so it
changes as the model does.
"""

from dataclasses import dataclass
from datetime import timedelta
from typing import Optional

from config import config
from db.base import AggyBaseModel, get_db_con
from db.propagation import inherit_votes_from_duplicates
from neighbors.graph import neighbor_similarities, similarity_between

from .canonical import canonical_url
from .labels import labels_for, pair_key
from .model import model_for, pair_features

# The signals a group can be built from, in the order they are tried.
#
# The canonical URL is as close to certain as duplicate detection gets: two
# items whose URLs reduce to the same string are the same article, so its
# confidence is a flat 1.0.
#
# The text embedding is the near-duplicate signal, and its confidence is the
# measured cosine similarity of the two articles rather than a constant -- a
# borderline collapse should be visible as a borderline number. It is tried
# second because a URL match needs no vectors and no walk, and because when
# both agree the certain one should be what the row records.
SIGNAL_CANONICAL_URL = "canonical_url"
CANONICAL_URL_CONFIDENCE = 1.0
SIGNAL_TEXT_EMBEDDING = "text_embedding"
# The same picture, posted twice: two articles whose preview pictures have
# fingerprints a few bits apart (see dedup/fingerprint.py). Its confidence is
# the share of the 64 bits that agree, so an exact match is 1.0 and the
# loosest match the threshold admits is visibly lower. Tried between the other
# two: it needs no vectors and no walk, and it is close to certain once the
# logo guards have passed, but it says nothing when an article has no picture.
SIGNAL_IMAGE_HASH = "image_hash"


@dataclass
class DuplicateMatch:
    """The group an item should join, and what put it there.

    ``members`` is every item to write into the group. Joining an established
    group that is just the new item; when two so-far-ungrouped items pair up it
    is both of them, because the group does not exist until they are written.
    """

    user_hash: str
    group_hash: str
    signal: str
    confidence: float
    members: tuple = ()

    @property
    def rows(self) -> tuple:
        """Every item this match puts in the group, representative first and
        without repeats."""
        return tuple(dict.fromkeys((self.group_hash,) + tuple(self.members)))


def canonical_columns(url) -> tuple:
    """``(canonical_url, canonical_url_hash)`` for an item's URL.

    Both are None for a URL with no canonical form (not http(s), unparseable,
    a redirector loop), which reads as "no canonical-URL signal for this item".
    """
    canonical = canonical_url(url)
    if canonical is None:
        return None, None
    return canonical, AggyBaseModel.__insecure_hash__(canonical)


# Only items published near each other are candidates. The same story
# republished months later is not a duplicate worth hiding, and the window is
# also what keeps the candidate set small enough to compare at all. Items with
# no publish date fall back to when they were stored, which is the same
# fallback the feed's own date filter uses.
_PUBLISHED = "COALESCE(i.date_published, i.created_at)"
_WINDOW_SQL = (
    f" AND {_PUBLISHED} >= %s::timestamptz - make_interval(days => %s)"
    f" AND {_PUBLISHED} <= %s::timestamptz + make_interval(days => %s)"
)


def _window_params(published, window_days) -> tuple:
    return (published, window_days, published, window_days)


def _canonical_match(cur, row: dict) -> Optional[DuplicateMatch]:
    """The group this item joins on the strength of its canonical URL, if any.

    Prefers an established group's representative. Failing that, another of
    this account's items with the same canonical URL starts one, the earlier
    published of the two being the representative.
    """
    canonical_hash = row.get("canonical_url_hash")
    if not canonical_hash:
        return None

    user_hash = row["user_hash"]
    window_days = config.get_int("DUPLICATE_WINDOW_DAYS")
    max_group = config.get_int("DUPLICATE_MAX_GROUP")
    window = _window_params(row["published"], window_days)

    # An established group of this account's, matched against its
    # representative only. A NULL group_hash never satisfies the
    # representative test, so ungrouped rows are skipped here.
    cur.execute(
        "SELECT d.group_hash, (SELECT COUNT(*) FROM item_duplicates m"
        "  WHERE m.user_hash = d.user_hash"
        "   AND m.group_hash = d.group_hash) AS group_size "
        "FROM item_duplicates d "
        "JOIN items i ON i.url_hash = d.item_url_hash "
        "WHERE d.user_hash = %s AND d.item_url_hash = d.group_hash "
        "AND i.canonical_url_hash = %s AND i.url_hash <> %s" + _WINDOW_SQL + " "
        f"ORDER BY {_PUBLISHED} ASC, i.url_hash LIMIT 1",
        (user_hash, canonical_hash, row["url_hash"]) + window,
    )
    existing = cur.fetchone()
    if existing:
        if existing["group_size"] >= max_group:
            # the backstop: leave it visible rather than grow the group
            return None
        return DuplicateMatch(
            user_hash=user_hash,
            group_hash=existing["group_hash"],
            signal=SIGNAL_CANONICAL_URL,
            confidence=CANONICAL_URL_CONFIDENCE,
            members=(row["url_hash"],),
        )

    # No group yet, so look for another of this account's items to start one
    # with -- one that is either unexamined or examined and still ungrouped.
    cur.execute(
        "SELECT i.url_hash, " + _PUBLISHED + " AS published "
        "FROM feed_items c "
        "JOIN items i ON i.url_hash = c.item_url_hash "
        "LEFT JOIN item_duplicates d ON d.user_hash = c.user_hash"
        " AND d.item_url_hash = c.item_url_hash "
        "WHERE c.user_hash = %s "
        "AND i.canonical_url_hash = %s AND i.url_hash <> %s "
        "AND d.group_hash IS NULL" + _WINDOW_SQL + " "
        f"ORDER BY {_PUBLISHED} ASC, i.url_hash LIMIT 1",
        (user_hash, canonical_hash, row["url_hash"]) + window,
    )
    peer = cur.fetchone()
    if not peer:
        return None

    # The earlier published of the pair anchors the group, so the group's
    # identity does not depend on which of the two the job reached first.
    pair = sorted(
        ((row["published"], row["url_hash"]), (peer["published"], peer["url_hash"])),
    )
    return DuplicateMatch(
        user_hash=user_hash,
        group_hash=pair[0][1],
        signal=SIGNAL_CANONICAL_URL,
        confidence=CANONICAL_URL_CONFIDENCE,
        members=(pair[1][1],),
    )


def _within_window(left, right, window_days: int) -> bool:
    """Whether two publish dates are close enough to be the same story.

    The same article republished months later is not a duplicate worth hiding.
    An item with no date of either kind cannot be placed in time at all, so it
    is not collapsed -- leaving it visible is the cheaper mistake.
    """
    if left is None or right is None:
        return False
    return abs(left - right) <= timedelta(days=window_days)


# What the embedding signal needs to know about a candidate: when it was
# published, whether it is already in a group, and how big that group is.
#
# The model wants more than that -- a headline, a site, an author, a picture --
# and those columns are only selected when there is a model to read them, so
# an install still on the constant threshold pays nothing for a feature set
# nothing is going to look at. The image embedding is the reason this is worth
# splitting: it is a full vector per candidate.
_CANDIDATE_COLUMNS = (
    "SELECT i.url_hash, " + _PUBLISHED + " AS published, d.group_hash, ("
    " SELECT COUNT(*) FROM item_duplicates m"
    "  WHERE m.user_hash = %s AND m.group_hash = d.group_hash) AS group_size"
)
_FEATURE_COLUMNS = ", i.title, i.url, i.author, i.image_embeddings"
_CANDIDATE_FROM = (
    " FROM items i "
    "LEFT JOIN item_duplicates d ON d.user_hash = %s AND d.item_url_hash = i.url_hash "
    "WHERE i.url_hash = ANY(%s)"
)


def _candidate_info(
    cur, user_hash: str, url_hashes, with_features: bool = False
) -> dict:
    url_hashes = [h for h in dict.fromkeys(url_hashes) if h]
    if not url_hashes:
        return {}
    sql = _CANDIDATE_COLUMNS + (_FEATURE_COLUMNS if with_features else "")
    cur.execute(sql + _CANDIDATE_FROM, (user_hash, user_hash, url_hashes))
    return {row["url_hash"]: row for row in cur.fetchall()}


def same_story(
    subject: dict, other: dict, sim: float, model, verdict: Optional[bool]
) -> bool:
    """Whether these two articles are the same story.

    Three authorities, in order. Your own verdict on the pair wins outright:
    you looked at both articles, which is more than anything here can do. Then
    the model, once you have judged enough pairs for one to exist. Then the
    hand-picked constant, which is where every install starts and where one
    that never reviews anything stays.
    """
    if verdict is not None:
        return verdict
    if model is None:
        return sim >= config.get_float("DUPLICATE_SIMILARITY_THRESHOLD")
    probability = model.probability(pair_features(subject, other, sim))
    return probability >= config.get_float("DUPLICATE_MODEL_DECISION")


def _same_story(subject, other, sim, model, verdicts, url_hash) -> bool:
    """``same_story`` with this pair's verdict looked up for it."""
    return same_story(
        subject,
        other,
        sim,
        model,
        verdicts.get(pair_key(url_hash, other["url_hash"])),
    )


def _embedding_match(cur, row: dict) -> Optional[DuplicateMatch]:
    """The group this item joins on the strength of its content, if any.

    The candidates are the item's neighbours in the graph -- the articles a
    walk found nearest to it. The article has always been placed in the graph
    by the time this runs: examining it is the second half of the pass that
    placed it (see ``neighbors.graph``).

    Whether a candidate is the *same story* is then decided by ``same_story``:
    your own verdict on the pair if you have given one, else this account's
    model if it has enough labels to have one, else the hand-picked constant.
    Candidates are drawn from ``DUPLICATE_CANDIDATE_FLOOR`` rather than the
    constant so a model is shown the band the constant declines -- with no
    model nothing in that band is grouped, which is exactly the old behaviour.

    The star rule is what makes this more than "pick the nearest": joining an
    established group means matching its *representative*, and the neighbour
    that led us to the group is very often not it. So the representative is
    judged directly, and a group whose representative is not the same story is
    declined even though one of its members was.
    """
    window_days = config.get_int("DUPLICATE_WINDOW_DAYS")
    max_group = config.get_int("DUPLICATE_MAX_GROUP")
    user_hash = row["user_hash"]
    url_hash = row["url_hash"]

    model = model_for(user_hash)
    floor = min(
        config.get_float("DUPLICATE_CANDIDATE_FLOOR"),
        config.get_float("DUPLICATE_SIMILARITY_THRESHOLD"),
    )
    candidates = [
        (neighbor_hash, sim)
        for neighbor_hash, sim in neighbor_similarities(cur, user_hash, url_hash)
        if sim >= floor
    ]
    if not candidates:
        return None

    with_features = model is not None
    infos = _candidate_info(
        cur, user_hash, [h for h, _ in candidates], with_features=with_features
    )
    # Representatives are looked up in the same pass: a candidate's group is
    # anchored by an item that need not be a neighbour of ours at all.
    representatives = {
        info["group_hash"] for info in infos.values() if info["group_hash"]
    }
    infos.update(
        _candidate_info(
            cur,
            user_hash,
            representatives - set(infos),
            with_features=with_features,
        )
    )
    # The subject's own columns, for the same reason the candidates' are read:
    # a pair's features are about both articles. Only the model needs them.
    subject = (
        _candidate_info(cur, user_hash, [url_hash], with_features=True).get(
            url_hash, row
        )
        if with_features
        else row
    )
    verdicts = labels_for(
        cur, user_hash, [(url_hash, other) for other in infos if other != url_hash]
    )

    for candidate_hash, sim in candidates:
        info = infos.get(candidate_hash)
        if info is None:
            continue

        group_hash = info["group_hash"]
        if group_hash is None:
            # Neither is in a group, so the two of them start one, anchored by
            # the earlier published -- the same rule the URL signal uses, so
            # the group's identity does not depend on processing order.
            if not _same_story(subject, info, sim, model, verdicts, url_hash):
                continue
            if not _within_window(row["published"], info["published"], window_days):
                continue
            pair = sorted(
                (
                    (row["published"], url_hash),
                    (info["published"], candidate_hash),
                ),
            )
            return DuplicateMatch(
                user_hash=user_hash,
                group_hash=pair[0][1],
                signal=SIGNAL_TEXT_EMBEDDING,
                confidence=sim,
                members=(pair[1][1],),
            )

        representative = infos.get(group_hash)
        if representative is None:
            continue
        if info["group_size"] >= max_group:
            # the backstop: leave it visible rather than grow the group
            continue
        if not _within_window(
            row["published"], representative["published"], window_days
        ):
            continue
        # Judged against the representative, not inherited from the neighbour:
        # A being near B and B being near C does not make A near C, and taking
        # that closure is exactly how a mega-group happens.
        representative_sim = (
            sim
            if group_hash == candidate_hash
            else similarity_between(cur, url_hash, group_hash)
        )
        if representative_sim is None:
            continue
        if not _same_story(
            subject, representative, representative_sim, model, verdicts, url_hash
        ):
            continue
        return DuplicateMatch(
            user_hash=user_hash,
            group_hash=group_hash,
            signal=SIGNAL_TEXT_EMBEDDING,
            confidence=representative_sim,
            members=(url_hash,),
        )

    return None


# Articles of this account whose picture is within ``max_distance`` bits of a
# given fingerprint. Distance is counted in SQL (XOR, then count the set bits)
# so only the matches come back. Scoped through feed_items, which is what an
# account holds; DISTINCT because one article can sit in several feeds.
_SAME_PICTURE_SQL = """
SELECT i.url_hash,
       COALESCE(i.date_published, i.created_at) AS published,
       bit_count((i.image_hash # %(hash)s)::bit(64)) AS distance
FROM items i
WHERE i.image_hash IS NOT NULL
  AND i.url_hash <> %(url_hash)s
  AND LEAST(i.image_width, i.image_height) >= %(min_side)s
  AND bit_count((i.image_hash # %(hash)s)::bit(64)) <= %(max_distance)s
  AND EXISTS (SELECT 1 FROM feed_items f
              WHERE f.user_hash = %(user_hash)s AND f.item_url_hash = i.url_hash)
"""


def _picture(cur, url_hash: str) -> Optional[dict]:
    cur.execute(
        "SELECT image_hash, image_width, image_height FROM items WHERE url_hash = %s",
        (url_hash,),
    )
    row = cur.fetchone()
    if row is None or row["image_hash"] is None:
        return None
    return row


def is_post_sized(picture: Optional[dict]) -> bool:
    """Whether a picture is big enough to be a post rather than an icon."""
    if picture is None:
        return False
    side = min(picture["image_width"] or 0, picture["image_height"] or 0)
    return side >= config.get_int("DUPLICATE_IMAGE_MIN_SIDE")


def same_picture_items(cur, user_hash: str, url_hash: str, picture: dict) -> list:
    """This account's other articles showing the same picture, nearest first.

    Not limited to the duplicate window: the logo guard needs to count every
    article sharing the picture, however old.
    """
    cur.execute(
        _SAME_PICTURE_SQL + " ORDER BY distance ASC, published ASC, i.url_hash",
        {
            "hash": picture["image_hash"],
            "url_hash": url_hash,
            "user_hash": user_hash,
            "min_side": config.get_int("DUPLICATE_IMAGE_MIN_SIDE"),
            "max_distance": config.get_int("DUPLICATE_IMAGE_MAX_DISTANCE"),
        },
    )
    return list(cur.fetchall())


def _picture_distance(cur, left_hash: str, right_hash: str) -> Optional[int]:
    cur.execute(
        "SELECT bit_count((l.image_hash # r.image_hash)::bit(64)) AS distance "
        "FROM items l, items r WHERE l.url_hash = %s AND r.url_hash = %s "
        "AND l.image_hash IS NOT NULL AND r.image_hash IS NOT NULL",
        (left_hash, right_hash),
    )
    row = cur.fetchone()
    return None if row is None else int(row["distance"])


def _picture_confidence(distance: int) -> float:
    return 1.0 - distance / 64.0


def _image_match(cur, row: dict) -> Optional[DuplicateMatch]:
    """The group this item joins because it shows the same picture as another
    of this account's articles, if any.

    Three guards stand between "same picture" and "same post", all aimed at
    the picture a site puts on every article:

      * the picture has to be post sized (``DUPLICATE_IMAGE_MIN_SIDE``), which
        rules out icons, avatars and badges;
      * it must not be shared by more than ``DUPLICATE_IMAGE_MAX_SHARED`` of
        your other articles, which rules out a site's stock banner, however
        large: a repost is seen a few times, a logo is seen on everything;
      * a pair you said is not a duplicate is never grouped, as with every
        other signal.

    Then the same star rule as the text signal: joining an established group
    means the representative itself shows the same picture.
    """
    user_hash = row["user_hash"]
    url_hash = row["url_hash"]
    picture = _picture(cur, url_hash)
    if not is_post_sized(picture):
        return None

    matches = same_picture_items(cur, user_hash, url_hash, picture)
    if not matches:
        return None
    if len(matches) > config.get_int("DUPLICATE_IMAGE_MAX_SHARED"):
        return None

    window_days = config.get_int("DUPLICATE_WINDOW_DAYS")
    max_group = config.get_int("DUPLICATE_MAX_GROUP")
    max_distance = config.get_int("DUPLICATE_IMAGE_MAX_DISTANCE")
    infos = _candidate_info(cur, user_hash, [m["url_hash"] for m in matches])
    representatives = {
        info["group_hash"] for info in infos.values() if info["group_hash"]
    }
    infos.update(_candidate_info(cur, user_hash, representatives - set(infos)))
    verdicts = labels_for(
        cur, user_hash, [(url_hash, other) for other in infos if other != url_hash]
    )

    for match in matches:
        candidate_hash = match["url_hash"]
        info = infos.get(candidate_hash)
        if info is None:
            continue
        if verdicts.get(pair_key(url_hash, candidate_hash)) is False:
            continue

        group_hash = info["group_hash"]
        if group_hash is None:
            if not _within_window(row["published"], info["published"], window_days):
                continue
            pair = sorted(
                ((row["published"], url_hash), (info["published"], candidate_hash))
            )
            return DuplicateMatch(
                user_hash=user_hash,
                group_hash=pair[0][1],
                signal=SIGNAL_IMAGE_HASH,
                confidence=_picture_confidence(match["distance"]),
                members=(pair[1][1],),
            )

        representative = infos.get(group_hash)
        if representative is None or info["group_size"] >= max_group:
            continue
        if not _within_window(
            row["published"], representative["published"], window_days
        ):
            continue
        verdict = verdicts.get(pair_key(url_hash, group_hash))
        if verdict is False:
            continue
        distance = (
            match["distance"]
            if group_hash == candidate_hash
            else _picture_distance(cur, url_hash, group_hash)
        )
        if verdict is not True and (distance is None or distance > max_distance):
            # The representative shows some other picture: this one matched a
            # member that joined on its text. Same rule as the text signal,
            # matching a member is not matching the group.
            continue
        return DuplicateMatch(
            user_hash=user_hash,
            group_hash=group_hash,
            signal=SIGNAL_IMAGE_HASH,
            confidence=_picture_confidence(distance or 0),
            members=(url_hash,),
        )

    return None


def find_duplicate_group(cur, row: dict) -> Optional[DuplicateMatch]:
    """The group this item belongs to for this account, or None if it is the
    only copy the account holds.

    ``row`` needs ``user_hash``, ``url_hash``, ``canonical_url_hash`` and
    ``published``.

    The canonical URL is tried first, the picture second and the text
    embedding last, so a pair that several signals would group is recorded
    under the most certain one.

    Every candidate query is scoped to ``user_hash``: an item another account
    holds is not a candidate, however identical it is.

    Pure lookup: the returned ``group_hash`` can name an item that has no group
    yet, which is why the match carries every row to write rather than just the
    joining one. ``record_membership`` does the writing.
    """
    # Already in a group for this account. Worth checking because pairing two
    # ungrouped items writes both of them, so an item can be grouped before the
    # job reaches it -- and looking for a second group for it is how one set of
    # duplicates ends up split across two.
    cur.execute(
        "SELECT 1 FROM item_duplicates "
        "WHERE user_hash = %s AND item_url_hash = %s AND group_hash IS NOT NULL",
        (row["user_hash"], row["url_hash"]),
    )
    if cur.fetchone():
        return None

    return (
        _canonical_match(cur, row)
        or _image_match(cur, row)
        or _embedding_match(cur, row)
    )


def record_membership(cur, match: DuplicateMatch) -> None:
    """Write ``match``'s rows, creating the group if it does not exist yet.

    The representative's own row is what makes a group exist (its
    ``item_url_hash`` equals its ``group_hash``), so it goes first.

    The upsert only ever fills in a group on a row that has none, so an item
    already in a group is never moved into another one -- which is what keeps
    groups from drifting as the re-sweep revisits their neighbours.
    """
    for url_hash in match.rows:
        cur.execute(
            "INSERT INTO item_duplicates "
            "(user_hash, item_url_hash, group_hash, signal, confidence) "
            "VALUES (%s, %s, %s, %s, %s) "
            "ON CONFLICT (user_hash, item_url_hash) DO UPDATE SET "
            "group_hash = EXCLUDED.group_hash, signal = EXCLUDED.signal, "
            "confidence = EXCLUDED.confidence, checked_at = NOW() "
            "WHERE item_duplicates.group_hash IS NULL",
            (
                match.user_hash,
                url_hash,
                match.group_hash,
                match.signal,
                match.confidence,
            ),
        )


def record_examined(cur, user_hash: str, url_hash: str) -> None:
    """Note that this item was examined for this account and is not a duplicate
    of anything the account holds.

    These rows are the re-sweep's queue, not bookkeeping for its own sake: an
    item becomes a duplicate later when a second copy arrives, and without a
    record of having looked there is no way to tell "unique" from "not yet
    examined". ``checked_at`` moves so the sweep works oldest-first.
    """
    cur.execute(
        "INSERT INTO item_duplicates (user_hash, item_url_hash) VALUES (%s, %s) "
        "ON CONFLICT (user_hash, item_url_hash) DO UPDATE SET checked_at = NOW() "
        "WHERE item_duplicates.group_hash IS NULL",
        (user_hash, url_hash),
    )


def group_members(user_hash: str, group_hash: str) -> list:
    """Every item in one of this account's groups, representative included."""
    with get_db_con() as cur:
        cur.execute(
            "SELECT item_url_hash, group_hash, signal, confidence, checked_at "
            "FROM item_duplicates "
            "WHERE user_hash = %s AND group_hash = %s ORDER BY item_url_hash",
            (user_hash, group_hash),
        )
        return cur.fetchall()


# The re-examination queue: examined, still ungrouped, and not looked at
# recently.
#
# Most of the time an article that becomes a duplicate later is caught without
# this: the *second* copy is examined when it arrives, and pairing writes both
# rows. What this queue is for is the case nothing else revisits -- an item
# ``DUPLICATE_MAX_GROUP`` turned away from a group that has since shrunk, or a
# threshold that has since been lowered. Without a record of having looked,
# "unique" and "not yet examined" would be the same thing.
_RECHECK_SQL = """
SELECT d.user_hash, i.url_hash, i.url, i.canonical_url_hash,
       COALESCE(i.date_published, i.created_at) AS published
FROM item_duplicates d
JOIN items i ON i.url_hash = d.item_url_hash
WHERE d.group_hash IS NULL
  AND d.checked_at < NOW() - make_interval(days => %s)
ORDER BY d.checked_at ASC
LIMIT %s
"""


def recheck_rows(limit: int) -> list:
    """Articles due a second look, oldest check first.

    Read by the similarity pass with whatever is left of its batch once the
    articles waiting to be placed have had theirs -- a busy install should
    always spend its budget on articles it has never seen.
    """
    if limit <= 0:
        return []
    with get_db_con() as cur:
        cur.execute(_RECHECK_SQL, (config.get_int("DUPLICATE_RECHECK_DAYS"), limit))
        return cur.fetchall()


def examine_for_duplicates(row: dict) -> int:
    """Examine one (account, item) pair and group it if it matches. Returns 1
    if it joined a group.

    ``row`` needs ``user_hash``, ``url_hash``, ``url``, ``canonical_url_hash``
    and ``published``.

    Its own transaction, so one unusable URL costs that article and not the
    batch that contained it. ``canonical_url`` is filled in for a row that has
    none, which is pure CPU over a URL already stored and so needs no pass of
    its own.
    """
    with get_db_con() as cur:
        if row["canonical_url_hash"] is None:
            canonical, canonical_hash = canonical_columns(row["url"])
            cur.execute(
                "UPDATE items SET canonical_url = %s, canonical_url_hash = %s "
                "WHERE url_hash = %s",
                (canonical, canonical_hash, row["url_hash"]),
            )
            row = dict(row, canonical_url_hash=canonical_hash)

        match = find_duplicate_group(cur, row)
        if match is None:
            record_examined(cur, row["user_hash"], row["url_hash"])
        else:
            record_membership(cur, match)

    if match is None:
        return 0

    # A vote is about the content, so it covers every copy of it -- including
    # one that only just arrived. Every item this match wrote is newly grouped,
    # so every one of them can inherit. Done after the transaction above so a
    # failure here cannot undo the grouping.
    for url_hash in match.rows:
        inherit_votes_from_duplicates(match.user_hash, url_hash)
    return 1
