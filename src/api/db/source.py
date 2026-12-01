import json
import random
from datetime import datetime
from typing import Any, Dict, Optional

from pydantic import StringConstraints, HttpUrl
from typing_extensions import Annotated

from constants import (
    REDDIT_SOURCE_READ_INTERVAL_MINUTES,
    SOURCE_READ_INTERVAL_MINUTES,
)
from ingest.reddit_rate_limit import is_reddit_url
from .item_collection import ItemCollection

# Sentinel for update(): distinguishes "leave unchanged" from an explicit
# None ("reset to the server default").
_UNSET = object()

# Feed sources have no real URL to fetch; they carry a synthetic marker URL so
# the NOT NULL ``sources.url`` column and the HttpUrl route model are satisfied.
# The referenced feed lives in ``source_feed_hash``; this URL is never fetched.
FEED_SOURCE_URL_PREFIX = "https://feed.aggy.local/"


def feed_source_url(feed_hash: str) -> str:
    return f"{FEED_SOURCE_URL_PREFIX}{feed_hash}"


# Default palette for per-source colors: distinct mid-tone hues that read
# well as badge accents on both light and dark surfaces.
SOURCE_COLORS = [
    "#ef5350",  # red
    "#ec407a",  # pink
    "#ab47bc",  # purple
    "#7e57c2",  # deep purple
    "#5c6bc0",  # indigo
    "#42a5f5",  # blue
    "#26c6da",  # cyan
    "#26a69a",  # teal
    "#66bb6a",  # green
    "#9ccc65",  # light green
    "#d4b106",  # gold
    "#ffa726",  # orange
    "#ff7043",  # deep orange
    "#8d6e63",  # brown
]


class Source(ItemCollection):
    user_hash: str
    feed_hash: str
    name: Annotated[str, StringConstraints(strict=True, min_length=1)]
    url: HttpUrl
    # Set when the source was created from a template, so its parameters can
    # be edited later.
    template_name_hash: Optional[str] = None
    template_parameters: Optional[Dict[str, str]] = None
    # How often to check this source, in minutes. None uses the server-wide
    # SOURCE_READ_INTERVAL_MINUTES default.
    ingest_interval_minutes: Optional[int] = None
    # Display color (hex). Assigned randomly at creation, editable later.
    color: Optional[str] = None
    # When set, this source mirrors another of the user's feeds instead of an
    # RSS URL (see propagation.py). Ordinary RSS sources leave it None.
    source_feed_hash: Optional[str] = None
    # Which ingest backend turns this source into items (see ingest/backends).
    # "rss" fetches the URL and parses it as a feed, which is what every source
    # did before the other backends existed.
    kind: str = "rss"
    # Backend-specific settings: CSS selectors for "html", an entry limit and
    # cookie for "ytdlp", and so on. None for plain RSS sources.
    config: Optional[Dict[str, Any]] = None
    # When the person chose "stop checking" for this source. Set means the
    # ingest queue leaves it alone; its articles stay where they are.
    paused_at: Optional[datetime] = None

    @property
    def name_hash(self):
        return self.__insecure_hash__(self.name)

    @property
    def is_feed_source(self) -> bool:
        return self.source_feed_hash is not None

    @property
    def key(self):
        return f"USER:{self.user_hash}:FEED:{self.feed_hash}:SOURCE:{self.name_hash}"

    @property
    def items_key(self):
        return f"{self.key}:ITEMS"

    @property
    def _items_table(self) -> str:
        return "source_items"

    def _items_filter(self) -> tuple[str, tuple]:
        return (
            "c.user_hash = %s AND c.feed_hash = %s AND c.source_hash = %s",
            (self.user_hash, self.feed_hash, self.name_hash),
        )

    def _collection_keys(self) -> tuple[list[str], tuple]:
        return (
            ["user_hash", "feed_hash", "source_hash"],
            (self.user_hash, self.feed_hash, self.name_hash),
        )

    def exists(self) -> bool:
        with self.db_con() as cur:
            cur.execute(
                "SELECT 1 FROM sources "
                "WHERE user_hash = %s AND feed_hash = %s AND name_hash = %s",
                (self.user_hash, self.feed_hash, self.name_hash),
            )
            return cur.fetchone() is not None

    def create(self):
        if self.exists():
            raise Exception(f"Cannot create duplicate source {self.key}")

        if self.color is None:
            self.color = random.choice(SOURCE_COLORS)

        # Reddit sources default to the slower reddit cadence unless the caller
        # picked an explicit interval; a user can still override it afterwards.
        if self.ingest_interval_minutes is None and is_reddit_url(self.url):
            self.ingest_interval_minutes = REDDIT_SOURCE_READ_INTERVAL_MINUTES

        # Feed sources are mirrored by the fan-out, never fetched over HTTP, so
        # park their next_ingest_at far out to keep them off the ingest queue.
        next_ingest_sql = "'infinity'" if self.is_feed_source else "NOW()"

        with self.db_con() as cur:
            cur.execute(
                "INSERT INTO sources (user_hash, feed_hash, name_hash, name, url, "
                "template_name_hash, template_parameters, ingest_interval_minutes, "
                "color, source_feed_hash, kind, config, next_ingest_at) "
                f"VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                f"{next_ingest_sql})",
                (
                    self.user_hash,
                    self.feed_hash,
                    self.name_hash,
                    self.name,
                    str(self.url),
                    self.template_name_hash,
                    json.dumps(self.template_parameters)
                    if self.template_parameters is not None
                    else None,
                    self.ingest_interval_minutes,
                    self.color,
                    self.source_feed_hash,
                    self.kind,
                    json.dumps(self.config) if self.config is not None else None,
                ),
            )

    def update(
        self,
        name: str,
        url: str,
        template_parameters=None,
        ingest_interval=_UNSET,
        color=_UNSET,
        config=_UNSET,
    ):
        """Update this source in place. Renaming changes name_hash; the
        source_items FK cascades so existing items stay attached. Resets
        next_ingest_at so the (possibly new) URL is fetched promptly.

        ``ingest_interval`` sets the per-source check frequency in minutes;
        pass ``None`` to reset it to the server default, or leave it out to
        keep the current value."""
        new_name_hash = self.__insecure_hash__(name)
        interval_sql = ""
        interval_params: tuple = ()
        if ingest_interval is not _UNSET:
            interval_sql = "ingest_interval_minutes = %s, "
            interval_params = (ingest_interval,)
        if color is not _UNSET and color is not None:
            interval_sql += "color = %s, "
            interval_params = interval_params + (color,)
        if config is not _UNSET:
            interval_sql += "config = %s, "
            interval_params = interval_params + (
                json.dumps(config) if config is not None else None,
            )
        with self.db_con() as cur:
            cur.execute(
                "UPDATE sources SET name = %s, name_hash = %s, url = %s, "
                "template_parameters = COALESCE(%s, template_parameters), "
                f"{interval_sql}"
                "next_ingest_at = NOW() "
                "WHERE user_hash = %s AND feed_hash = %s AND name_hash = %s",
                (
                    name,
                    new_name_hash,
                    str(url),
                    json.dumps(template_parameters)
                    if template_parameters is not None
                    else None,
                )
                + interval_params
                + (
                    self.user_hash,
                    self.feed_hash,
                    self.name_hash,
                ),
            )
        self.name = name
        self.url = url
        if template_parameters is not None:
            self.template_parameters = template_parameters
        if ingest_interval is not _UNSET:
            self.ingest_interval_minutes = ingest_interval
        if color is not _UNSET and color is not None:
            self.color = color
        if config is not _UNSET:
            self.config = config

    def set_paused(self, paused: bool) -> None:
        """Stop checking this source, or start again.

        Resuming puts it at the front of the queue, so a source that has been
        paused for a month is caught up now rather than at its next slot.
        """
        with self.db_con() as cur:
            if paused:
                cur.execute(
                    "UPDATE sources SET paused_at = COALESCE(paused_at, NOW()) "
                    "WHERE user_hash = %s AND feed_hash = %s AND name_hash = %s "
                    "RETURNING paused_at",
                    (self.user_hash, self.feed_hash, self.name_hash),
                )
                row = cur.fetchone()
                self.paused_at = row["paused_at"] if row else None
            else:
                cur.execute(
                    "UPDATE sources SET paused_at = NULL, next_ingest_at = NOW() "
                    "WHERE user_hash = %s AND feed_hash = %s AND name_hash = %s "
                    "AND source_feed_hash IS NULL",
                    (self.user_hash, self.feed_hash, self.name_hash),
                )
                self.paused_at = None

    def delete(self):
        with self.db_con() as cur:
            cur.execute(
                "DELETE FROM sources "
                "WHERE user_hash = %s AND feed_hash = %s AND name_hash = %s",
                (self.user_hash, self.feed_hash, self.name_hash),
            )

    @classmethod
    def cookie_for_item(cls, user_hash: str, item_url_hash: str) -> Optional[str]:
        """The cookie of a source of this user's that carries this item.

        Whatever gets a source past a site's door — an age gate, a consent
        banner, a signed-in session — is configured once on the source, and
        playback needs exactly the same thing: the listing and the video come
        from the same site. Without this, a source that ingests perfectly well
        still can't play any of its items.
        """
        with cls.db_con() as cur:
            cur.execute(
                "SELECT s.config FROM source_items si "
                "JOIN sources s ON s.user_hash = si.user_hash "
                " AND s.feed_hash = si.feed_hash AND s.name_hash = si.source_hash "
                "WHERE si.user_hash = %s AND si.item_url_hash = %s "
                " AND s.config IS NOT NULL",
                (user_hash, item_url_hash),
            )
            for row in cur.fetchall():
                cookie = (row["config"] or {}).get("cookie")
                if cookie:
                    return cookie
        return None

    @classmethod
    def for_item(
        cls, user_hash: str, item_url_hash: str, feed_hash: Optional[str] = None
    ) -> Optional["Source"]:
        """A source of this user's that carries this item, or None.

        An item can arrive through several sources; the one that actually
        fetched it beats one mirroring another feed, and one in `feed_hash`
        beats the rest, so a re-scrape runs the backend the reader expects.
        """
        with cls.db_con() as cur:
            cur.execute(
                "SELECT s.feed_hash, s.name_hash FROM source_items si "
                "JOIN sources s ON s.user_hash = si.user_hash "
                " AND s.feed_hash = si.feed_hash AND s.name_hash = si.source_hash "
                "WHERE si.user_hash = %s AND si.item_url_hash = %s "
                "ORDER BY (s.source_feed_hash IS NOT NULL), "
                " (s.feed_hash IS DISTINCT FROM %s) "
                "LIMIT 1",
                (user_hash, item_url_hash, feed_hash),
            )
            row = cur.fetchone()
        if row is None:
            return None
        return cls.read(
            user_hash=user_hash,
            feed_hash=row["feed_hash"],
            source_hash=row["name_hash"],
        )

    def trigger_ingest(self, now=False):
        # Compare against the database clock (next_ingest_at is TIMESTAMPTZ);
        # a naive Python datetime here breaks when app/DB timezones differ.
        if now:
            target_sql = "NOW()"
            params = ()
        else:
            target_sql = (
                "NOW() + make_interval(mins => COALESCE(ingest_interval_minutes, %s))"
            )
            params = (SOURCE_READ_INTERVAL_MINUTES,)

        # Mirrors the Redis ZADD lt=True semantics: only move next_ingest_at
        # earlier, never later.
        with self.db_con() as cur:
            cur.execute(
                f"UPDATE sources SET next_ingest_at = LEAST(next_ingest_at, {target_sql}) "
                "WHERE user_hash = %s AND feed_hash = %s AND name_hash = %s",
                params + (self.user_hash, self.feed_hash, self.name_hash),
            )

    def push_next_ingest(self):
        """Push the next scheduled ingest a full interval out from now."""
        with self.db_con() as cur:
            cur.execute(
                "UPDATE sources SET next_ingest_at = NOW() + "
                "make_interval(mins => COALESCE(ingest_interval_minutes, %s)) "
                "WHERE user_hash = %s AND feed_hash = %s AND name_hash = %s",
                (
                    SOURCE_READ_INTERVAL_MINUTES,
                    self.user_hash,
                    self.feed_hash,
                    self.name_hash,
                ),
            )

    def mark_ingested(self):
        with self.db_con() as cur:
            cur.execute(
                "UPDATE sources SET last_ingested_at = NOW(), last_ingest_error = NULL "
                "WHERE user_hash = %s AND feed_hash = %s AND name_hash = %s",
                (self.user_hash, self.feed_hash, self.name_hash),
            )

    def mark_ingest_error(self, error: str):
        with self.db_con() as cur:
            cur.execute(
                "UPDATE sources SET last_ingested_at = NOW(), last_ingest_error = %s "
                "WHERE user_hash = %s AND feed_hash = %s AND name_hash = %s",
                (error[:500], self.user_hash, self.feed_hash, self.name_hash),
            )

    @classmethod
    def read(cls, user_hash, feed_hash, source_hash):
        with cls.db_con() as cur:
            cur.execute(
                "SELECT name, url, template_name_hash, template_parameters, "
                "ingest_interval_minutes, color, source_feed_hash, kind, config, "
                "paused_at FROM sources "
                "WHERE user_hash = %s AND feed_hash = %s AND name_hash = %s",
                (user_hash, feed_hash, source_hash),
            )
            row = cur.fetchone()

        if row:
            return cls(
                user_hash=user_hash,
                feed_hash=feed_hash,
                name=row["name"],
                url=row["url"],
                template_name_hash=row["template_name_hash"],
                template_parameters=row["template_parameters"],
                ingest_interval_minutes=row["ingest_interval_minutes"],
                color=row["color"],
                source_feed_hash=row["source_feed_hash"],
                kind=row["kind"],
                config=row["config"],
                paused_at=row["paused_at"],
            )
        raise ValueError("Source not found")

    @classmethod
    def read_by_key(cls, source_key):
        try:
            _, user_hash, _, feed_hash, _, source_hash = source_key.split(":")
        except ValueError:
            return None
        try:
            return cls.read(
                user_hash=user_hash,
                feed_hash=feed_hash,
                source_hash=source_hash,
            )
        except ValueError:
            return None
