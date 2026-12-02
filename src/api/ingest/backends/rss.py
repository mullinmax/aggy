"""The original ingest backend: fetch a URL and parse it as RSS/Atom."""

import logging
import re
from typing import List

import feedparser
import requests
from bs4 import BeautifulSoup

from config import config
from db.item import ItemLoose
from db.source import Source
from ingest.errors import FeedRetired, IngestError
from ingest import redlib
from ingest.item.rss import ingest_rss_item
from ingest.reddit_rate_limit import is_reddit_url, reddit_get


def feed_headers() -> dict:
    # A descriptive User-Agent matters: reddit.com and others rate-limit
    # anonymous/default agents far more aggressively.
    return {
        "User-Agent": (
            f"aggy/{config.get('BUILD_VERSION')} "
            "(self-hosted feed aggregator; +https://github.com/mullinmax/aggy)"
        )
    }


# Reddit switched off every public RSS feed (subreddit, user, search, front
# page) on 13 November 2026. The feed URLs still resolve but answer HTTP 404
# with an empty Atom document from rss.reddit.com, which reads like a typo in
# the subreddit name. Say what actually happened instead.
# Only ever shown when no Redlib is configured (with one, reddit isn't asked
# for the feed at all), so it names the missing setting rather than leaving a
# person who did run the bridge to wonder why it wasn't used.
REDDIT_RSS_ENDED = (
    "Reddit ended public RSS feeds on 13 Nov 2026, so reddit.com no longer "
    "serves this feed. aggy reads Reddit through the Redlib bridge instead, "
    "but REDLIB_HOST isn't set on the aggy-api container, so it didn't use "
    'one. See "Reddit" in the README.'
)


# How much of a failed response to quote back. Enough for a bridge's one-line
# explanation, not enough to put a stack trace in the sources list.
ERROR_MESSAGE_MAX_CHARS = 300

# Bridges wrap their failures in a whole error page — a greeting, an apology,
# then the node version and git hash. The one line worth showing a user is
# labelled, so pull that out and drop the rest of the furniture.
_LABELLED_ERROR = re.compile(
    r"error message:\s*(?P<message>.+?)"
    r"(?=\s+(?:route|full route|node version|git hash|git date|path):|$)",
    re.IGNORECASE,
)


def _response_message(response) -> str:
    """The human-readable part of a failed response body, if there is one."""
    try:
        body = response.text[:4000]
    except Exception:
        return ""
    if not body.strip():
        return ""

    content_type = response.headers.get("Content-Type", "")
    if "html" in content_type or body.lstrip().startswith("<"):
        body = BeautifulSoup(body, "html.parser").get_text(" ", strip=True)

    message = " ".join(body.split())

    labelled = _LABELLED_ERROR.search(message)
    if labelled:
        message = labelled.group("message").strip()

    if len(message) > ERROR_MESSAGE_MAX_CHARS:
        message = message[: ERROR_MESSAGE_MAX_CHARS - 1] + "…"
    return message


def fetch_items(source: Source) -> List[ItemLoose]:
    # Fetch the feed ourselves so failures produce a useful error instead of
    # feedparser silently returning zero entries (rss-bridge answers bad
    # parameters with an HTML error page, for example).
    #
    # reddit.com requests share a global adaptive throttle so all ingest jobs
    # stay under one budget and back off together on 429s.
    #
    # Since reddit ended its RSS feeds, reddit sources are read through Redlib
    # when one is configured. Redlib paces itself against the account it reads
    # as, so its requests skip the reddit throttle.
    url = str(source.url)
    via_redlib = None
    if is_reddit_url(url):
        via_redlib = redlib.base_url()
    if via_redlib:
        url = redlib.feed_url(url, via_redlib)
        fetch = requests.get
    else:
        fetch = reddit_get if is_reddit_url(url) else requests.get
    try:
        response = fetch(url, timeout=60, headers=feed_headers())
    except requests.RequestException as e:
        if via_redlib:
            raise IngestError(f"Could not reach Redlib: {e}") from e
        raise IngestError(f"Could not fetch feed: {e}") from e

    if response.status_code == 429:
        retry_after = response.headers.get("Retry-After")
        detail = f", retry after {retry_after}s" if retry_after else ""
        raise IngestError(f"Rate limited by feed server (HTTP 429{detail})")

    if response.status_code == 404 and is_reddit_url(url):
        raise FeedRetired(REDDIT_RSS_ENDED)

    if response.status_code != 200:
        # Bridges put the real reason in the body — "this route is empty",
        # "route not found", a stack trace — and the status code alone
        # ("HTTP 503") tells a user nothing they can act on.
        detail = _response_message(response)
        if via_redlib:
            raise IngestError(
                f"Redlib couldn't read this from Reddit (HTTP {response.status_code}"
                + (f": {detail}" if detail else "")
                + "). Check that REDDIT_SESSION_COOKIE is set and current; "
                'see "Reddit" in the README.'
            )
        raise IngestError(
            f"Feed request returned HTTP {response.status_code}"
            + (f": {detail}" if detail else "")
        )

    parsed = feedparser.parse(response.content)
    entries = parsed.entries

    if not entries:
        detail = ""
        if parsed.bozo and parsed.get("bozo_exception"):
            detail = f" ({parsed.bozo_exception})"
        elif is_reddit_url(source.url):
            # reddit answers a throttled or blocked request with a valid but
            # empty feed rather than an error, so an empty listing from a
            # subreddit that clearly has posts is almost always the throttle
            detail = " (reddit serves an empty feed when it is throttling)"
        raise IngestError(f"Feed returned no entries{detail}")

    # rss-bridge reports bridge failures as a 200 OK feed containing a single
    # item titled "Bridge returned error <code>! (<id>)". Treat that as a
    # failed ingest instead of ingesting the error as an article.
    bridge_errors = [
        e
        for e in entries
        if str(e.get("title", "")).startswith("Bridge returned error")
    ]
    if bridge_errors:
        raise IngestError(f"rss-bridge failed: {bridge_errors[0].get('title')}")

    logging.info(f"Source '{source.name}': feed has {len(entries)} entries")

    if via_redlib:
        return [
            _from_redlib(entry, via_redlib) for entry in entries if entry.get("link")
        ]
    return [ingest_rss_item(entry) for entry in entries if entry.get("link")]


def _from_redlib(entry, base: str) -> ItemLoose:
    """An item from a Redlib feed, pointed back at reddit.

    Links become the reddit post they mirror, so items match what was stored
    before reddit ended RSS. The post's image comes from the feed's enclosure,
    which saves asking reddit's post JSON for it (refused while logged out).
    """
    entry["link"] = redlib.link_to_reddit(entry.get("link"), base)
    for content in entry.get("content") or []:
        content["value"] = redlib.to_reddit(content.get("value"), base)
    item = ingest_rss_item(entry)

    if item.media is None:
        for enclosure in entry.get("enclosures") or []:
            href = redlib.link_to_reddit(enclosure.get("href"), base)
            if href and str(enclosure.get("type", "image")).startswith("image"):
                item.media = [{"type": "image", "url": href}]
                break
    return item
