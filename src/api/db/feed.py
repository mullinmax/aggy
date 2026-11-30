from pydantic import StringConstraints
from typing import List, Optional
from typing_extensions import Annotated

from config import config
from .item_collection import ItemCollection

# sort name -> ORDER BY clause; "best" is the pre-prediction default.
# Module-level because pydantic would treat an underscored class attribute
# as a private attr.
ITEM_SORTS = {
    "best": "c.score DESC, c.added_at DESC",
    "predicted": "c.predicted_score DESC NULLS LAST, c.added_at DESC",
    "predicted_asc": "c.predicted_score ASC NULLS LAST, c.added_at DESC",
    "controversial": "c.predicted_confidence ASC NULLS LAST, c.added_at DESC",
    "confident": "c.predicted_confidence DESC NULLS LAST, c.added_at DESC",
    "newest": "i.date_published DESC NULLS LAST, c.added_at DESC",
    "oldest": "i.date_published ASC NULLS LAST, c.added_at ASC",
}

# Sorts whose whole point is a strict, monotonic ranking of the model's
# prediction. The feed's UI marks threshold crossings in these orders with
# horizontal-rule dividers (e.g. where predicted votes fall from "upvote" to
# "neutral"), which only reads correctly if the list is truly monotonic — so
# these sorts skip the round-robin source interleaving the browse sorts use.
MONOTONIC_SORTS = {"predicted", "predicted_asc", "controversial", "confident"}

# How a duplicate group is collapsed, shared by the article list and the graph
# view so both hide exactly the same copies.
#
# Partitioning on COALESCE(group_hash, url_hash) makes every ungrouped item a
# group of one, so its rank is 1 and the collapse filter is a single condition.
# Partitioning on group_hash alone would instead put every ungrouped item in one
# NULL partition and hide all but one.
#
# Which member wins is decided over the rows the query actually returns, so
# hiding the top-scoring copy with a source or date filter promotes the next one
# rather than leaving the group unrepresented.
DUP_PARTITION = "COALESCE(d.group_hash, i.url_hash)"
DUP_ORDER = (
    "c.predicted_score DESC NULLS LAST, "
    "c.predicted_confidence DESC NULLS LAST, "
    "i.date_published ASC NULLS LAST, i.url_hash"
)

# How big the group is, counted across the whole feed rather than over the
# filtered rows. Whether an article arrived twice is a fact about the feed, not
# about the filters in force, so the badge's count keeps agreeing with the list
# that /feed/item_duplicates expands it into -- and "only duplicates" means the
# same thing whatever else is filtered.
DUP_GROUP_SIZE = (
    "CASE WHEN d.group_hash IS NULL THEN 1 ELSE ("
    " SELECT COUNT(*) FROM feed_items fc"
    " JOIN item_duplicates fd ON fd.user_hash = fc.user_hash"
    "  AND fd.item_url_hash = fc.item_url_hash"
    " WHERE fc.user_hash = c.user_hash AND fc.feed_hash = c.feed_hash"
    "  AND fd.group_hash = d.group_hash) END"
)


# date-filter name -> postgres interval. "all" (or None) means no cutoff.
# The cutoff runs against the item's publish date, falling back to when the
# feed picked it up for items that never carried one.
ITEM_AGE_WINDOWS = {
    "day": "1 day",
    "week": "7 days",
    "month": "30 days",
    "year": "365 days",
}

# How each post type is recognised lives in the items table itself, as
# generated columns that Postgres fills in whenever an item is written
# (migration V28 holds the definitions):
#
#   * has_image: a card image, an "image" or "gif" media entry, or an <img>
#     inside the (sanitized) content. Many feeds only put pictures in the body,
#     and the <img> half is the card's own fallback (parseItemContent in
#     app.js).
#   * has_video: a "video", "gif", "stream" or "embed" media entry, or a URL the
#     UI plays inline on its own (YouTube, .mp4, .webm; kept in step with
#     utils.is_playable_media_url and the frontend's youtubeId/isVideoFile).
#   * has_link_media: a "link" media entry (a link card).
#   * body_chars: the length of the content (or excerpt) with tags stripped.
#
# A single item can carry several on purpose: a clip has a poster image, a link
# post has a preview, so the filter is a set of overlapping tags rather than
# one label per item. Change a definition with a new migration, not here.

# The same picture test, for the ranker's has_preview_image feature (see
# ranking.engine), which reads items that need not be in any feed list.
HAS_IMAGE_SQL = "i.image_url IS NOT NULL OR i.content ~* '<img\\s'"

# Enough body text to be worth reading, rather than a bare pointer at another
# page. Reddit link posts and video listings sit well under this; even a
# one-paragraph article clears it. Compared against the stored body_chars, so
# it can change without a migration.
TEXT_BODY_MIN_CHARS = 120


def post_type_sql(post_type: str) -> Optional[str]:
    """SQL predicate for one post type, or None when the name is unknown.

    The types overlap by design: an article with a photo is both `image` and
    `text`, and a video keeps its `image` tag when it has a thumbnail, so
    ticking a box adds posts to the view instead of carving them up.

    Reads the flags the database stores on each item (migration V28), which
    are the predicates above evaluated once when the item is written rather
    than over every article's body on every request.
    """
    if post_type == "video":
        return "i.has_video"
    if post_type == "image":
        return "i.has_image"
    if post_type == "link":
        # a link card, or a post that is nothing but a pointer: no picture, no
        # video, and no body of its own
        return (
            "(i.has_link_media OR (NOT i.has_image AND NOT i.has_video"
            f" AND i.body_chars < {TEXT_BODY_MIN_CHARS}))"
        )
    if post_type == "text":
        return f"(i.body_chars >= {TEXT_BODY_MIN_CHARS})"
    return None


# Post types offered by the feed filter, in the order the UI shows them.
POST_TYPES = ("image", "video", "link", "text")


class Feed(ItemCollection):
    user_hash: str
    name: Annotated[str, StringConstraints(strict=True, min_length=1)]

    @property
    def key(self):
        return f"USER:{self.user_hash}:FEED:{self.name_hash}"

    @property
    def sources_key(self):
        return f"{self.key}:SOURCES"

    @property
    def items_key(self):
        return f"{self.key}:ITEMS"

    @property
    def name_hash(self):
        return self.__insecure_hash__(self.name)

    @property
    def _items_table(self) -> str:
        return "feed_items"

    def _items_filter(self) -> tuple[str, tuple]:
        return (
            "c.user_hash = %s AND c.feed_hash = %s",
            (self.user_hash, self.name_hash),
        )

    def _collection_keys(self) -> tuple[list[str], tuple]:
        return (["user_hash", "feed_hash"], (self.user_hash, self.name_hash))

    @property
    def source_hashes(self) -> List[str]:
        with self.db_con() as cur:
            cur.execute(
                "SELECT name_hash FROM sources "
                "WHERE user_hash = %s AND feed_hash = %s",
                (self.user_hash, self.name_hash),
            )
            return [row["name_hash"] for row in cur.fetchall()]

    @property
    def sources(self):
        # Local import to avoid a circular dependency at module load time.
        from .source import Source

        # Feed sources (source_feed_hash set) are mirrored by the ingest
        # fan-out, never fetched, so the ingest scheduler skips them here.
        # Paused sources are left out too: everything that reads this list
        # fetches or re-scrapes what it returns.
        with self.db_con() as cur:
            cur.execute(
                "SELECT user_hash, feed_hash, name_hash, name, url, color, "
                "kind, config FROM sources "
                "WHERE user_hash = %s AND feed_hash = %s "
                "AND source_feed_hash IS NULL AND paused_at IS NULL",
                (self.user_hash, self.name_hash),
            )
            rows = cur.fetchall()

        return [
            Source(
                user_hash=row["user_hash"],
                feed_hash=row["feed_hash"],
                name=row["name"],
                url=row["url"],
                color=row["color"],
                kind=row["kind"],
                config=row["config"],
            )
            for row in rows
        ]

    def sources_with_stats(self) -> List[dict]:
        """Sources in this feed plus item count and last ingest time.

        Includes feed sources; for those, ``source_feed_name`` carries the
        referenced feed's display name so the UI can label them.
        """
        with self.db_con() as cur:
            cur.execute(
                "SELECT s.name, s.url, s.name_hash, s.feed_hash, s.last_ingested_at, "
                "s.last_ingest_error, s.template_name_hash, s.template_parameters, "
                "s.ingest_interval_minutes, s.color, s.source_feed_hash, s.kind, "
                "s.paused_at, sf.name AS source_feed_name, "
                "(SELECT COUNT(*) FROM source_items si "
                " WHERE si.user_hash = s.user_hash AND si.feed_hash = s.feed_hash "
                " AND si.source_hash = s.name_hash) AS item_count "
                "FROM sources s "
                "LEFT JOIN feeds sf ON sf.user_hash = s.user_hash "
                " AND sf.name_hash = s.source_feed_hash "
                "WHERE s.user_hash = %s AND s.feed_hash = %s "
                "ORDER BY s.name",
                (self.user_hash, self.name_hash),
            )
            return cur.fetchall()

    def _item_filters(
        self,
        include_read: bool = True,
        source_hashes: Optional[List[str]] = None,
        post_types: Optional[List[str]] = None,
        max_age: Optional[str] = None,
    ) -> tuple:
        """The WHERE fragments the filter panel produces, and their parameters.

        Shared by the article list and the graph view. The graph is a picture of
        the same feed you were just looking at, so "filtered" has to mean the
        same thing in both -- and the only way to be sure of that is one
        definition.
        """
        sql = ""
        params: tuple = ()

        if not include_read:
            # "hide read" hides items voted on in any feed (shared votes).
            # Asked of item_states directly rather than of user_item_votes: the
            # same answer (the view keeps only rows with a score), but the
            # planner can estimate an anti-join, and through the view it
            # guessed one row in two hundred survived and picked per-row
            # lookups for the whole feed. item_states_votes_idx serves it.
            sql += (
                " AND NOT EXISTS (SELECT 1 FROM item_states hv"
                " WHERE hv.user_hash = c.user_hash"
                " AND hv.item_url_hash = c.item_url_hash"
                " AND hv.score IS NOT NULL)"
            )
        if source_hashes is not None:
            sql += (
                " AND EXISTS (SELECT 1 FROM source_items sf"
                " WHERE sf.user_hash = c.user_hash AND sf.feed_hash = c.feed_hash"
                " AND sf.item_url_hash = c.item_url_hash"
                " AND sf.source_hash = ANY(%s))"
            )
            params = params + (list(source_hashes),)
        # Post-type filter: keep items matching any ticked type. An empty list
        # would match nothing, which is what an all-boxes-cleared filter panel
        # should show, so it is honoured rather than treated as "no filter".
        if post_types is not None:
            predicates = [
                clause
                for clause in (post_type_sql(post_type) for post_type in post_types)
                if clause is not None
            ]
            sql += f" AND ({' OR '.join(predicates)})" if predicates else " AND FALSE"

        # Items with no publish date fall back to when the feed picked them up,
        # so a date filter never silently drops undated items that only just
        # arrived.
        window = ITEM_AGE_WINDOWS.get(max_age) if max_age else None
        if window is not None:
            sql += " AND COALESCE(i.date_published, c.added_at) >= NOW() - %s::interval"
            params = params + (window,)

        return sql, params

    def query_items_with_sources(
        self,
        skip=None,
        limit=None,
        sort: str = "best",
        include_read: bool = True,
        source_hashes: Optional[List[str]] = None,
        post_types: Optional[List[str]] = None,
        max_age: Optional[str] = None,
        collapse_duplicates: Optional[bool] = None,
        only_duplicates: bool = False,
    ):
        """Like ``query_items`` but pairs each item with its source name and
        the user's item state / model prediction.

        Returns (item, meta) tuples where meta carries source_name,
        user_score, is_read, predicted_score, predicted_confidence,
        duplicate_count and duplicate_group.

        - ``include_read=False`` hides items the user has already voted on.
        - ``collapse_duplicates`` shows one member of each duplicate group --
          the one the current model scores highest, which is the point of the
          feature -- and reports how many others it stands for. ``None`` takes
          the ``DUPLICATE_COLLAPSE_DEFAULT`` setting; False returns every
          member, which is how "show me everything" stays possible.
        - ``only_duplicates`` keeps just the articles that arrived more than
          once, for reviewing what the collapse is hiding. It composes with
          ``collapse_duplicates``: collapsed, it is one row per duplicated
          story; uncollapsed, it is every copy of them.
        - ``source_hashes`` restricts to items produced by those sources.
        - ``post_types`` keeps items matching any of ``POST_TYPES`` ("image",
          "video", "link", "text"); the types overlap, so an illustrated
          article answers to both "image" and "text". ``None`` (or every type)
          keeps all.
        - ``max_age`` is a key of ``ITEM_AGE_WINDOWS`` ("day", "week",
          "month", "year") keeping only items published within that window;
          ``None`` (or "all") keeps every item.

        Browse sorts interleave sources within the sort order: each source's
        best item first (ordered by the sort key), then each source's
        second-best, and so on, so the feed mixes sources instead of long runs
        of one. The prediction-ranked sorts (``MONOTONIC_SORTS``) skip that
        interleaving and return items in strict sort order instead.
        """
        from .item import ItemStrict

        order_by = ITEM_SORTS.get(sort, ITEM_SORTS["best"])
        # the same sort keys, without table prefixes, for the outer
        # interleave query where every column is already flattened
        outer_order = order_by.replace("c.", "").replace("i.", "")
        if collapse_duplicates is None:
            collapse_duplicates = config.get_bool("DUPLICATE_COLLAPSE_DEFAULT")

        # Which member of a duplicate group is shown: whichever the current
        # model scores highest, then the most confident, then the earliest
        # published (credit the original), then the hash so it is stable. A
        # group whose members have no predictions yet falls through to the date,
        # and the next scoring pass re-resolves it.
        #
        # Partitioning on COALESCE(group_hash, url_hash) makes every ungrouped
        # item a group of one, so its rank is 1 and the collapse filter below is
        # a single condition. Partitioning on group_hash alone would instead put
        # every ungrouped item in one NULL partition and hide all but one.
        #
        # Which member wins is decided over the rows this view actually shows,
        # so that hiding the top-scoring copy with a source or date filter
        # promotes the next one rather than leaving the group unrepresented.
        dup_partition = DUP_PARTITION
        dup_order = DUP_ORDER

        # The list is built in two halves, because the expensive part of a
        # feed is its width, not its length.
        #
        # Ranking -- the duplicate collapse, the per-source interleave, the
        # sort and the page cut -- has to look at every article in the feed,
        # but only needs a handful of small columns from each. Carrying whole
        # articles through it (bodies, embedding vectors) made every sort spill
        # to disk to keep 20 rows. So the ranking half carries only keys and
        # scores, and the second half fetches the full article, its read state,
        # list membership and source label for just the page being returned.
        #
        # Votes are shared across feeds: user_score comes from the user's latest
        # vote on the item in any feed (user_item_votes), so a vote cast in one
        # feed shows here too. is_read stays per-feed (from item_states).
        #
        # The source shown on a card is the first of the item's sources by
        # hash, worked out for the whole feed in one pass; an item that arrived
        # through several sources still appears once.
        sql = (
            "SELECT c.user_hash, c.feed_hash, c.item_url_hash, "
            "c.score, c.added_at, c.predicted_score, c.predicted_confidence, "
            "i.date_published, "
            "src.source_hash AS source_name_hash, "
            "d.group_hash AS duplicate_group, "
            f"ROW_NUMBER() OVER (PARTITION BY {dup_partition} "
            f"ORDER BY {dup_order}) AS dup_rank, "
            "COALESCE(gs.size, 1) AS dup_group_size "
            "FROM feed_items c "
            "JOIN items i ON i.url_hash = c.item_url_hash "
            "LEFT JOIN item_duplicates d ON d.user_hash = c.user_hash"
            " AND d.item_url_hash = c.item_url_hash"
            " AND d.group_hash IS NOT NULL "
            # DUP_GROUP_SIZE, counted once per group for the whole feed rather
            # than once per row. Same count; but the per-row subquery made the
            # planner expect a costly query and spend longer JIT-compiling it
            # than running it.
            "LEFT JOIN ("
            " SELECT fd.group_hash, COUNT(*) AS size FROM item_duplicates fd"
            " JOIN feed_items fc ON fc.user_hash = fd.user_hash"
            "  AND fc.item_url_hash = fd.item_url_hash"
            " WHERE fd.user_hash = %s AND fc.feed_hash = %s"
            "  AND fd.group_hash IS NOT NULL"
            " GROUP BY fd.group_hash) gs ON gs.group_hash = d.group_hash "
            "LEFT JOIN ("
            " SELECT si.item_url_hash, MIN(si.source_hash) AS source_hash"
            " FROM source_items si WHERE si.user_hash = %s AND si.feed_hash = %s"
            " GROUP BY si.item_url_hash) src"
            " ON src.item_url_hash = c.item_url_hash "
            "WHERE c.user_hash = %s AND c.feed_hash = %s"
        )
        params: tuple = (self.user_hash, self.name_hash) * 3

        filter_sql, filter_params = self._item_filters(
            include_read=include_read,
            source_hashes=source_hashes,
            post_types=post_types,
            max_age=max_age,
        )
        sql += filter_sql
        params = params + filter_params

        # The duplicate filter has to run *before* source_rank is computed,
        # which is why that window moved out to its own layer: ranking over
        # rows that are then hidden leaves the round-robin interleave with
        # holes, and the feed shows runs of one source where a rank is missing.
        dup_conditions = []
        if collapse_duplicates:
            dup_conditions.append("b.dup_rank = 1")
        if only_duplicates:
            dup_conditions.append("b.dup_group_size > 1")
        dup_filter = f" WHERE {' AND '.join(dup_conditions)}" if dup_conditions else ""
        sql = (
            "SELECT b.*, ROW_NUMBER() OVER (PARTITION BY b.source_name_hash "
            f"ORDER BY {outer_order}) AS source_rank "
            f"FROM ({sql}) b{dup_filter}"
        )

        # Prediction-ranked sorts stay strictly monotonic (see MONOTONIC_SORTS);
        # the browse sorts interleave sources by round-robin rank first. The
        # item hash breaks the remaining ties, so paging through equal scores
        # neither repeats nor skips an article.
        outer_sort = (
            outer_order if sort in MONOTONIC_SORTS else f"q.source_rank, {outer_order}"
        )
        sql = (
            "SELECT q.*, ROW_NUMBER() OVER "
            f"(ORDER BY {outer_sort}, q.item_url_hash) AS page_pos "
            f"FROM ({sql}) q ORDER BY page_pos"
        )
        if limit is not None and limit >= 0:
            sql += " LIMIT %s"
            params = params + (limit,)
        if skip is not None and skip > 0:
            sql += " OFFSET %s"
            params = params + (skip,)

        # Only now, for the page alone, the article itself and what the card
        # shows around it. Embedding vectors are left behind: the list never
        # shows them, and they are the widest thing an item holds.
        sql = (
            "SELECT i.url_hash, i.url, i.title, i.author, i.domain, i.excerpt, "
            "i.content, i.image_url, i.media, i.date_published, "
            "p.predicted_score, p.predicted_confidence, uv.score AS user_score, "
            "p.duplicate_group, p.dup_group_size, "
            "st.is_read AS is_read, "
            "EXISTS (SELECT 1 FROM list_items li"
            " WHERE li.user_hash = p.user_hash"
            "  AND li.item_url_hash = p.item_url_hash) AS in_list, "
            "s.name AS source_name, s.color AS source_color "
            f"FROM ({sql}) p "
            "JOIN items i ON i.url_hash = p.item_url_hash "
            "LEFT JOIN item_states st ON st.user_hash = p.user_hash"
            " AND st.feed_hash = p.feed_hash"
            " AND st.item_url_hash = p.item_url_hash "
            "LEFT JOIN user_item_votes uv ON uv.user_hash = p.user_hash"
            " AND uv.item_url_hash = p.item_url_hash "
            "LEFT JOIN sources s ON s.user_hash = p.user_hash"
            " AND s.feed_hash = p.feed_hash AND s.name_hash = p.source_name_hash "
            "ORDER BY p.page_pos"
        )

        with self.db_con() as cur:
            # JIT compiling pays off on long analytical queries, not on one
            # that runs in a fraction of a second: on a 25,000 article feed it
            # spent over a second compiling a query that then ran in 300 ms,
            # and on slower hardware the compile is slower still.
            cur.execute("SET LOCAL jit = off")
            cur.execute(sql, params)
            rows = cur.fetchall()

        results = []
        for row in rows:
            if not row:
                continue
            # an ungrouped item is a group of one, so this is 0 for it
            group_size = row.pop("dup_group_size", 1) or 1
            meta = {
                "source_name": row.pop("source_name", None),
                "source_color": row.pop("source_color", None),
                "user_score": row.pop("user_score", None),
                "is_read": row.pop("is_read", None),
                "in_list": row.pop("in_list", None),
                "predicted_score": row.pop("predicted_score", None),
                "predicted_confidence": row.pop("predicted_confidence", None),
                "duplicate_group": row.pop("duplicate_group", None),
                "duplicate_count": group_size - 1,
            }
            results.append((ItemStrict.from_row(row), meta))
        return results

    def duplicate_group_members(self, group_hash: str) -> List[dict]:
        """Every member of a duplicate group that is in this feed, in the order
        the feed would pick a survivor from.

        Same ordering as the ``dup_rank`` window in
        ``query_items_with_sources``, so the first row is the one the feed is
        currently showing and the rest are what its badge stands for.

        Groups are per account, and this is scoped to both this account and
        this feed, so it can only ever return copies the caller holds.
        """
        with self.db_con() as cur:
            cur.execute(
                "SELECT i.url_hash, i.url, i.title, i.date_published, "
                "c.predicted_score, c.predicted_confidence, "
                "d.signal, d.confidence, ("
                " SELECT s.name FROM source_items si"
                " JOIN sources s ON s.user_hash = si.user_hash"
                "  AND s.feed_hash = si.feed_hash AND s.name_hash = si.source_hash"
                " WHERE si.user_hash = c.user_hash AND si.feed_hash = c.feed_hash"
                "  AND si.item_url_hash = c.item_url_hash LIMIT 1) AS source_name "
                "FROM item_duplicates d "
                "JOIN items i ON i.url_hash = d.item_url_hash "
                "JOIN feed_items c ON c.item_url_hash = d.item_url_hash "
                " AND c.user_hash = %s AND c.feed_hash = %s "
                "WHERE d.user_hash = c.user_hash AND d.group_hash = %s "
                "ORDER BY c.predicted_score DESC NULLS LAST, "
                " c.predicted_confidence DESC NULLS LAST, "
                " i.date_published ASC NULLS LAST, i.url_hash",
                (self.user_hash, self.name_hash, group_hash),
            )
            return cur.fetchall()

    def related_items(self, item_url_hash: str, limit: int = 5) -> List[tuple]:
        """The articles in this feed most like the given one, best first.

        Read straight out of the neighbour graph (see ``neighbors.graph``), in
        both directions: an article's own list is its nearest, and the articles
        that named *it* are near it too by the same measurement. Taking the
        higher similarity when both directions hold an edge is not arbitrary --
        cosine is symmetric, so they describe the same measurement, and the
        larger of the two is the more recently computed one.

        Members of the article's own duplicate group are left out. They are the
        same story rather than a related one, the feed already collapses them,
        and the badge on the card is where they belong.

        Scoped to this feed as well as this account, because the graph is: the
        question the reader is asking is what *else in this feed* is like the
        thing they are reading.

        Returns (item, meta) pairs like ``query_items_with_sources``, with the
        measured similarity alongside the usual per-feed metadata.
        """
        from .item import ItemStrict

        with self.db_con() as cur:
            cur.execute(
                "WITH edges AS ("
                " SELECT neighbor_url_hash AS other, similarity FROM item_neighbors"
                "  WHERE user_hash = %s AND feed_hash = %s AND item_url_hash = %s"
                " UNION ALL"
                " SELECT item_url_hash AS other, similarity FROM item_neighbors"
                "  WHERE user_hash = %s AND feed_hash = %s AND neighbor_url_hash = %s"
                "), best AS ("
                " SELECT other, MAX(similarity) AS similarity FROM edges GROUP BY other"
                ") "
                "SELECT i.*, b.similarity, "
                "c.predicted_score, c.predicted_confidence, "
                "uv.score AS user_score, st.is_read AS is_read, "
                "EXISTS (SELECT 1 FROM list_items li"
                " WHERE li.user_hash = c.user_hash"
                "  AND li.item_url_hash = c.item_url_hash) AS in_list, "
                "d.group_hash AS duplicate_group, "
                f"{DUP_GROUP_SIZE} AS dup_group_size, "
                "src.name AS source_name, src.color AS source_color "
                "FROM best b "
                "JOIN items i ON i.url_hash = b.other "
                "JOIN feed_items c ON c.item_url_hash = b.other"
                " AND c.user_hash = %s AND c.feed_hash = %s "
                "LEFT JOIN item_duplicates d ON d.user_hash = c.user_hash"
                " AND d.item_url_hash = c.item_url_hash"
                " AND d.group_hash IS NOT NULL "
                "LEFT JOIN item_states st ON st.user_hash = c.user_hash"
                " AND st.feed_hash = c.feed_hash"
                " AND st.item_url_hash = c.item_url_hash "
                "LEFT JOIN user_item_votes uv ON uv.user_hash = c.user_hash"
                " AND uv.item_url_hash = c.item_url_hash "
                "LEFT JOIN LATERAL ("
                " SELECT s.name, s.color FROM source_items si"
                " JOIN sources s ON s.user_hash = si.user_hash"
                "  AND s.feed_hash = si.feed_hash AND s.name_hash = si.source_hash"
                " WHERE si.user_hash = c.user_hash AND si.feed_hash = c.feed_hash"
                "  AND si.item_url_hash = c.item_url_hash LIMIT 1) src ON TRUE "
                # Not the article itself, not another copy of it, and not
                # something the measurement puts on the far side of the sphere:
                # a node can end up in a short link list for want of anything
                # nearer, and "-80% alike" is not a related article.
                "WHERE b.other <> %s AND b.similarity > 0 AND NOT EXISTS ("
                " SELECT 1 FROM item_duplicates d"
                " JOIN item_duplicates target ON target.user_hash = d.user_hash"
                "  AND target.group_hash = d.group_hash"
                " WHERE d.user_hash = %s AND d.item_url_hash = b.other"
                "  AND d.group_hash IS NOT NULL AND target.item_url_hash = %s) "
                "ORDER BY b.similarity DESC, i.url_hash LIMIT %s",
                (
                    self.user_hash,
                    self.name_hash,
                    item_url_hash,
                    self.user_hash,
                    self.name_hash,
                    item_url_hash,
                    self.user_hash,
                    self.name_hash,
                    item_url_hash,
                    self.user_hash,
                    item_url_hash,
                    limit,
                ),
            )
            rows = cur.fetchall()

        results = []
        for row in rows:
            duplicate_group = row.pop("duplicate_group", None)
            meta = {
                "similarity": row.pop("similarity", None),
                "source_name": row.pop("source_name", None),
                "source_color": row.pop("source_color", None),
                "user_score": row.pop("user_score", None),
                "is_read": row.pop("is_read", None),
                "in_list": row.pop("in_list", None),
                "predicted_score": row.pop("predicted_score", None),
                "predicted_confidence": row.pop("predicted_confidence", None),
                "duplicate_group": duplicate_group,
                "duplicate_count": ((row.pop("dup_group_size", 1) or 1) - 1)
                if duplicate_group
                else 0,
            }
            results.append((ItemStrict.from_row(row), meta))
        return results

    # One article as the article list returns it: body, media, vote state and
    # all. Selected by hash rather than by page, so the callers that want a
    # specific article (the graph opening a node, the duplicate queue showing a
    # pair) get exactly the shape the feed's own cards render from, and get it
    # without paging the feed to find it.
    _FULL_ITEM_SQL = (
        "SELECT i.*, "
        "c.predicted_score, c.predicted_confidence, "
        "uv.score AS user_score, st.is_read AS is_read, "
        "EXISTS (SELECT 1 FROM list_items li"
        " WHERE li.user_hash = c.user_hash"
        "  AND li.item_url_hash = c.item_url_hash) AS in_list, "
        "d.group_hash AS duplicate_group, "
        f"{DUP_GROUP_SIZE} AS dup_group_size, "
        "src.name AS source_name, src.color AS source_color "
        "FROM feed_items c "
        "JOIN items i ON i.url_hash = c.item_url_hash "
        "LEFT JOIN item_duplicates d ON d.user_hash = c.user_hash"
        " AND d.item_url_hash = c.item_url_hash"
        " AND d.group_hash IS NOT NULL "
        "LEFT JOIN item_states st ON st.user_hash = c.user_hash"
        " AND st.feed_hash = c.feed_hash"
        " AND st.item_url_hash = c.item_url_hash "
        "LEFT JOIN user_item_votes uv ON uv.user_hash = c.user_hash"
        " AND uv.item_url_hash = c.item_url_hash "
        "LEFT JOIN LATERAL ("
        " SELECT s.name, s.color FROM source_items si"
        " JOIN sources s ON s.user_hash = si.user_hash"
        "  AND s.feed_hash = si.feed_hash AND s.name_hash = si.source_hash"
        " WHERE si.user_hash = c.user_hash AND si.feed_hash = c.feed_hash"
        "  AND si.item_url_hash = c.item_url_hash LIMIT 1) src ON TRUE "
        "WHERE c.user_hash = %s AND c.feed_hash = %s "
    )

    @staticmethod
    def _split_item_row(row):
        """One row from ``_FULL_ITEM_SQL`` as (article, per-feed metadata)."""
        from .item import ItemStrict

        duplicate_group = row.pop("duplicate_group", None)
        meta = {
            "source_name": row.pop("source_name", None),
            "source_color": row.pop("source_color", None),
            "user_score": row.pop("user_score", None),
            "is_read": row.pop("is_read", None),
            "in_list": row.pop("in_list", None),
            "predicted_score": row.pop("predicted_score", None),
            "predicted_confidence": row.pop("predicted_confidence", None),
            "duplicate_group": duplicate_group,
            "duplicate_count": ((row.pop("dup_group_size", 1) or 1) - 1)
            if duplicate_group
            else 0,
        }
        return ItemStrict.from_row(row), meta

    def item(self, item_url_hash: str):
        """One article of this feed, in full, or (None, None).

        The graph view's node payload leaves the article's body out -- it is
        drawing dots, and a thousand sanitised HTML bodies is most of the
        payload for none of the picture. Opening one from the graph therefore
        fetches it, and this is that fetch.

        Scoped to this feed as well as this account, so it can only ever return
        something the caller already holds.
        """
        with self.db_con() as cur:
            cur.execute(
                self._FULL_ITEM_SQL + "AND c.item_url_hash = %s",
                (self.user_hash, self.name_hash, item_url_hash),
            )
            row = cur.fetchone()

        if not row:
            return None, None
        return self._split_item_row(row)

    def items_by_hash(self, item_url_hashes) -> dict:
        """Several articles of this feed in full, keyed by hash.

        The duplicate queue shows two articles as the feed's own cards draw
        them, and it holds a few pairs ahead so answering one does not mean
        waiting for the next. That is a dozen articles wanted at once, and a
        query each is a dozen round trips for one screen.
        """
        wanted = [h for h in dict.fromkeys(item_url_hashes) if h]
        if not wanted:
            return {}
        with self.db_con() as cur:
            cur.execute(
                self._FULL_ITEM_SQL + "AND c.item_url_hash = ANY(%s)",
                (self.user_hash, self.name_hash, wanted),
            )
            rows = cur.fetchall()
        return {row["url_hash"]: self._split_item_row(row) for row in rows}

    def graph(
        self,
        limit: Optional[int] = 300,
        sort: str = "newest",
        include_read: bool = True,
        source_hashes: Optional[List[str]] = None,
        post_types: Optional[List[str]] = None,
        max_age: Optional[str] = None,
        collapse_duplicates: Optional[bool] = None,
        only_duplicates: bool = False,
    ) -> tuple:
        """The neighbour graph over this feed, as (nodes, edges).

        Every filter the article list takes, this takes too, and through the
        same code (``_item_filters`` and the DUP_* expressions): the graph is a
        picture of the feed you were just looking at, so "filtered" has to mean
        the same thing in both. ``sort`` picks which end of the feed a limited
        window keeps, using the same orders the list offers.

        ``limit=None`` draws the whole filtered feed. That is the honest option
        for a feed of a few thousand and an expensive one for a feed of a
        hundred thousand, which is why it is a choice rather than the default.

        Edges are the stored links with *both* ends inside the window. An edge
        to an article the window left out is not drawn half way off the canvas;
        it is simply not drawn, so what you see is a true subgraph.

        The graph stores each link in both directions (see V25). Here they are
        folded into one undirected edge per pair, keyed on the hash pair in a
        fixed order, because two lines drawn on top of each other is just a
        thicker line.
        """
        order = ITEM_SORTS.get(sort, ITEM_SORTS["newest"])
        if collapse_duplicates is None:
            collapse_duplicates = config.get_bool("DUPLICATE_COLLAPSE_DEFAULT")

        # Only the columns the drawing needs. `i.*` would pull every article's
        # body and both embedding vectors, which for a whole feed is most of a
        # megabyte per hundred articles to place some dots.
        sql = (
            "SELECT i.url_hash, i.url, i.title, i.date_published, "
            "i.image_url, i.media, "
            "c.predicted_score, c.predicted_confidence, "
            # the sort runs in the layer above, where the duplicate columns
            # live, so every column ITEM_SORTS can name has to survive to it
            "c.score, c.added_at, "
            "uv.score AS user_score, st.is_read AS is_read, "
            "d.group_hash AS duplicate_group, "
            "src.name AS source_name, src.color AS source_color, "
            f"ROW_NUMBER() OVER (PARTITION BY {DUP_PARTITION} "
            f"ORDER BY {DUP_ORDER}) AS dup_rank, "
            f"{DUP_GROUP_SIZE} AS dup_group_size "
            "FROM feed_items c "
            "JOIN items i ON i.url_hash = c.item_url_hash "
            "LEFT JOIN item_states st ON st.user_hash = c.user_hash"
            " AND st.feed_hash = c.feed_hash"
            " AND st.item_url_hash = c.item_url_hash "
            "LEFT JOIN user_item_votes uv ON uv.user_hash = c.user_hash"
            " AND uv.item_url_hash = c.item_url_hash "
            "LEFT JOIN item_duplicates d ON d.user_hash = c.user_hash"
            " AND d.item_url_hash = c.item_url_hash"
            " AND d.group_hash IS NOT NULL "
            "LEFT JOIN LATERAL ("
            " SELECT s.name, s.color FROM source_items si"
            " JOIN sources s ON s.user_hash = si.user_hash"
            "  AND s.feed_hash = si.feed_hash AND s.name_hash = si.source_hash"
            " WHERE si.user_hash = c.user_hash AND si.feed_hash = c.feed_hash"
            "  AND si.item_url_hash = c.item_url_hash LIMIT 1) src ON TRUE "
            "WHERE c.user_hash = %s AND c.feed_hash = %s"
        )
        params: tuple = (self.user_hash, self.name_hash)

        filter_sql, filter_params = self._item_filters(
            include_read=include_read,
            source_hashes=source_hashes,
            post_types=post_types,
            max_age=max_age,
        )
        sql += filter_sql
        params = params + filter_params

        # The duplicate conditions read the window columns, so they belong in a
        # layer above the query that computes them -- the same shape the article
        # list uses.
        conditions = []
        if collapse_duplicates:
            conditions.append("b.dup_rank = 1")
        if only_duplicates:
            conditions.append("b.dup_group_size > 1")
        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        outer_order = order.replace("c.", "").replace("i.", "")
        sql = f"SELECT b.* FROM ({sql}) b{where} ORDER BY {outer_order}"
        if limit is not None:
            sql += " LIMIT %s"
            params = params + (limit,)

        with self.db_con() as cur:
            cur.execute(sql, params)
            nodes = cur.fetchall()
            drawn = [node["url_hash"] for node in nodes]

            if not drawn:
                return [], []

            cur.execute(
                "SELECT LEAST(item_url_hash, neighbor_url_hash) AS source, "
                "GREATEST(item_url_hash, neighbor_url_hash) AS target, "
                "MAX(similarity) AS similarity "
                "FROM item_neighbors "
                "WHERE user_hash = %s AND feed_hash = %s "
                "AND item_url_hash = ANY(%s) AND neighbor_url_hash = ANY(%s) "
                "GROUP BY 1, 2 ORDER BY 1, 2",
                (self.user_hash, self.name_hash, drawn, drawn),
            )
            edges = cur.fetchall()

        # sort and duplicate bookkeeping, not article fields
        for node in nodes:
            for column in ("dup_rank", "dup_group_size", "score", "added_at"):
                node.pop(column, None)
        return nodes, edges

    def stats(self) -> dict:
        """Dashboard summary numbers: total items, unvoted items, and the
        average posts per day over the last 30 days (or since the first
        item arrived, whichever window is shorter)."""
        with self.db_con() as cur:
            cur.execute(
                "SELECT COUNT(*) AS total, "
                "COUNT(*) FILTER (WHERE st.score IS NULL) AS unread, "
                "COUNT(*) FILTER "
                " (WHERE c.added_at >= NOW() - INTERVAL '30 days') AS recent, "
                "MIN(c.added_at) AS first_added_at "
                "FROM feed_items c "
                "LEFT JOIN item_states st ON st.user_hash = c.user_hash"
                " AND st.feed_hash = c.feed_hash"
                " AND st.item_url_hash = c.item_url_hash "
                "WHERE c.user_hash = %s AND c.feed_hash = %s",
                (self.user_hash, self.name_hash),
            )
            row = cur.fetchone()
            cur.execute("SELECT NOW() AS now")
            now = cur.fetchone()["now"]

        days = 30.0
        if row["first_added_at"] is not None:
            age_days = (now - row["first_added_at"]).total_seconds() / 86400
            days = max(1.0, min(30.0, age_days))
        posts_per_day = (row["recent"] or 0) / days

        return {
            "feed_item_count": row["total"] or 0,
            "feed_unread_count": row["unread"] or 0,
            "feed_posts_per_day": round(posts_per_day, 1),
        }

    def exists(self) -> bool:
        with self.db_con() as cur:
            cur.execute(
                "SELECT 1 FROM feeds WHERE user_hash = %s AND name_hash = %s",
                (self.user_hash, self.name_hash),
            )
            return cur.fetchone() is not None

    def create(self):
        if self.exists():
            raise Exception(f"Feed with name {self.name} already exists")

        with self.db_con() as cur:
            cur.execute(
                "INSERT INTO feeds (user_hash, name_hash, name) VALUES (%s, %s, %s)",
                (self.user_hash, self.name_hash, self.name),
            )

        return self.key

    def rename(self, new_name: str):
        """Rename this feed in place.

        The name_hash is derived from the name, so it changes too. The
        sources, feed_items, item_states, and ranking_model_stats foreign
        keys are ON UPDATE CASCADE, so every source, item, vote, and model
        stat stays attached to the feed under its new hash.
        """
        new_name_hash = self.__insecure_hash__(new_name)
        with self.db_con() as cur:
            cur.execute(
                "UPDATE feeds SET name = %s, name_hash = %s "
                "WHERE user_hash = %s AND name_hash = %s",
                (new_name, new_name_hash, self.user_hash, self.name_hash),
            )
        self.name = new_name

    def delete(self):
        # ON DELETE CASCADE removes sources, feed_items, source_items, and
        # item_states tied to this feed.
        with self.db_con() as cur:
            cur.execute(
                "DELETE FROM feeds WHERE user_hash = %s AND name_hash = %s",
                (self.user_hash, self.name_hash),
            )

    @classmethod
    def read(cls, user_hash, name_hash) -> Optional["Feed"]:
        with cls.db_con() as cur:
            cur.execute(
                "SELECT name FROM feeds WHERE user_hash = %s AND name_hash = %s",
                (user_hash, name_hash),
            )
            row = cur.fetchone()

        if row:
            return cls(user_hash=user_hash, name=row["name"])

        return None

    @classmethod
    def read_all(cls, user_hash) -> List["Feed"]:
        with cls.db_con() as cur:
            cur.execute(
                "SELECT name FROM feeds WHERE user_hash = %s",
                (user_hash,),
            )
            rows = cur.fetchall()

        return [cls(user_hash=user_hash, name=row["name"]) for row in rows]

    def add_source(self, source):
        source.user_hash = self.user_hash
        source.feed_hash = self.name_hash
        if not source.exists():
            source.create()

    def delete_source(self, source):
        source.delete()

    def item_url_hashes(self) -> List[str]:
        """Every item URL hash currently in this feed."""
        with self.db_con() as cur:
            cur.execute(
                "SELECT item_url_hash FROM feed_items "
                "WHERE user_hash = %s AND feed_hash = %s",
                (self.user_hash, self.name_hash),
            )
            return [row["item_url_hash"] for row in cur.fetchall()]

    def _downstream_feed_hashes(self) -> set:
        """Feed hashes that (transitively) source this feed — i.e. every feed
        this feed's items already flow into. Used to reject cycles."""
        seen: set = set()
        frontier = [self.name_hash]
        with self.db_con() as cur:
            while frontier:
                origin = frontier.pop()
                cur.execute(
                    "SELECT feed_hash FROM sources "
                    "WHERE user_hash = %s AND source_feed_hash = %s",
                    (self.user_hash, origin),
                )
                for row in cur.fetchall():
                    fh = row["feed_hash"]
                    if fh not in seen:
                        seen.add(fh)
                        frontier.append(fh)
        return seen

    def add_feed_source(self, origin_feed: "Feed", name: Optional[str] = None):
        """Add another of the user's feeds as a source of this feed.

        Every item already in ``origin_feed`` is mirrored into this feed right
        away, and future items are mirrored by the ingest fan-out. Raises
        ValueError if the two feeds are the same or if the link would create a
        cycle (the origin already receives this feed's items).
        """
        from .source import Source, feed_source_url
        from .propagation import propagate_items

        if origin_feed.name_hash == self.name_hash:
            raise ValueError("A feed cannot be a source of itself")
        if not origin_feed.exists():
            raise ValueError("Source feed not found")
        # A cycle forms when the origin already flows into this feed.
        if origin_feed.name_hash in self._downstream_feed_hashes():
            raise ValueError(
                "That feed already receives this feed's items; adding it would "
                "create a loop"
            )

        source = Source(
            user_hash=self.user_hash,
            feed_hash=self.name_hash,
            name=name.strip() if name and name.strip() else origin_feed.name,
            url=feed_source_url(origin_feed.name_hash),
            source_feed_hash=origin_feed.name_hash,
        )
        if source.exists():
            raise ValueError(
                f'A source named "{source.name}" already exists in this feed'
            )
        source.create()

        # Backfill: mirror the origin feed's current items into this feed (and
        # anything downstream of it). propagate_items finds this feed via the
        # source row just created.
        propagate_items(
            self.user_hash, origin_feed.name_hash, origin_feed.item_url_hashes()
        )
        return source
