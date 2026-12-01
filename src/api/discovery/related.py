"""Where an upvoted article is talked about elsewhere: signals that cost a request.

``discovery.mentions`` reads what an article links to for free. This module
asks the two sites that know more, once per upvoted article:

- **Reddit, "other discussions".** Every subreddit where the same link was
  posted (or, for a reddit post, where it was crossposted). An article the
  reader liked that also did well in r/somewhere is a pointer at r/somewhere.
- **YouTube.** The channels YouTube shows next to an upvoted video, and the
  channel behind a video that an upvoted article embeds or links (a video
  mention names no channel until it is looked up).

What comes back is stored as ordinary rows in ``item_mentions`` with an
``origin``, so the suggestions engine weighs it exactly like a link: a place
has to turn up for several upvoted articles before it is even checked, and is
then judged by the feed's own model like any other candidate.

**Rate limits.** Nothing here gets a budget of its own. Reddit requests go
through ``ingest.reddit_rate_limit.reddit_get``: the one adaptive throttle and
the 403 circuit breaker that every reddit request aggy makes already shares,
so a 429 caused here slows ingestion and the other way round. YouTube has no
shared throttle to join (ingestion only reads its feeds, behind the per-site
circuit breaker), so these requests respect that breaker, are spaced by
``DISCOVERY_YOUTUBE_REQUEST_INTERVAL_SECONDS``, and stop for an hour on the
first 429. On top of that each pass makes only a handful of requests.

Everything is best-effort and only ever runs for articles somebody upvoted.
"""

import json
import logging
import re
import threading
import time
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import requests

from config import config
from db.base import get_db_con
from discovery.mentions import (
    KIND_DOMAIN,
    KIND_SUBREDDIT,
    KIND_YOUTUBE_CHANNEL,
    KIND_YOUTUBE_VIDEO,
    Mention,
    mention_for_url,
)
from ingest import host_circuit
from ingest.item.reddit import is_reddit_post
from ingest.reddit_rate_limit import RedditBlocked, reddit_get

ORIGIN_REDDIT_DISCUSSION = "reddit_discussion"
ORIGIN_YOUTUBE_RELATED = "youtube_related"
ORIGIN_VIDEO_LINK = "video_link"

# Requests one pass may make to each site. The job runs every ten minutes, so
# this is at most 30 an hour per site, a small share of what ingestion uses.
REQUESTS_PER_PASS = 5
# Articles looked at per pass; most need no request and are just marked done.
BATCH_SIZE = 50
# A link posted in dozens of subreddits is spam or a megathread; past this
# many the rest say nothing.
MAX_SUBREDDITS_PER_ITEM = 15
MAX_CHANNELS_PER_ITEM = 25
# Linked videos looked up per article.
MAX_VIDEO_LOOKUPS_PER_ITEM = 3
# A reddit post below this score was most likely ignored or removed where it
# was posted, which says nothing about that subreddit wanting such links.
MIN_REDDIT_SCORE = 2
YOUTUBE_PAUSE_SECONDS = 3600

_REDDIT_POST_ID_RE = re.compile(r"/comments/([a-z0-9]+)", re.I)
_YT_INITIAL_DATA_RE = re.compile(r"ytInitialData\s*=\s*(\{.*?\})\s*;\s*</script>", re.S)
_YT_OWNER_RE = re.compile(r'"videoDetails":\{.{0,4000}?"channelId":"(UC[0-9A-Za-z_-]{22})"', re.S)
_CHANNEL_ID_RE = re.compile(r"^UC[0-9A-Za-z_-]{22}$")


class TryLater(Exception):
    """The site is rate limiting or refusing us: stop the pass, keep the article pending."""


def _user_agent() -> str:
    return (
        f"aggy/{config.get('BUILD_VERSION')} "
        "(self-hosted feed aggregator; +https://github.com/mullinmax/aggy)"
    )


# ---------- reddit: other discussions ----------


def _reddit_lookup_url(url: str) -> Optional[Tuple[str, dict]]:
    """The reddit request that lists where else this article was posted."""
    if is_reddit_post(url):
        match = _REDDIT_POST_ID_RE.search(urlsplit(url).path)
        if not match:
            return None
        return (
            f"https://www.reddit.com/duplicates/{match.group(1).lower()}.json",
            {"raw_json": 1, "limit": 50},
        )
    mention = mention_for_url(url)
    # an ordinary page or a video; not a subreddit, a profile or an image host
    if mention is None or mention[0] not in (KIND_DOMAIN, KIND_YOUTUBE_VIDEO):
        return None
    return (
        "https://www.reddit.com/api/info.json",
        {"url": url, "raw_json": 1, "limit": 50},
    )


def subreddits_in(payload, own_subreddit: Optional[str] = None) -> List[Mention]:
    """The subreddits of the posts in a reddit listing (or list of listings)."""
    listings = payload if isinstance(payload, list) else [payload]
    found: Dict[str, Mention] = {}
    for listing in listings:
        children = ((listing or {}).get("data") or {}).get("children") or []
        for child in children:
            post = (child or {}).get("data") or {}
            name = post.get("subreddit")
            if not name or post.get("subreddit_type") == "user" or name.startswith("u_"):
                continue
            if post.get("over_18") or (post.get("score") or 0) < MIN_REDDIT_SCORE:
                continue
            target = f"r/{name.lower()}"
            if own_subreddit and target == own_subreddit:
                continue
            permalink = post.get("permalink") or f"/r/{name}/"
            found.setdefault(
                target, (KIND_SUBREDDIT, target, f"https://www.reddit.com{permalink}")
            )
            if len(found) >= MAX_SUBREDDITS_PER_ITEM:
                return list(found.values())
    return list(found.values())


def reddit_discussions(url: str) -> Optional[List[Mention]]:
    """Subreddits where this article was also posted. None if it can't be asked.

    Raises ``TryLater`` when reddit is rate limiting or blocking us.
    """
    lookup = _reddit_lookup_url(url)
    if lookup is None:
        return None
    try:
        response = reddit_get(
            lookup[0], params=lookup[1], timeout=15, headers={"User-Agent": _user_agent()}
        )
    except RedditBlocked as e:
        raise TryLater(str(e))
    if response.status_code in (403, 429):
        raise TryLater(f"reddit answered HTTP {response.status_code}")
    if not response.ok:
        return []
    try:
        payload = response.json()
    except ValueError:
        return []
    own = mention_for_url(url) if is_reddit_post(url) else None
    return subreddits_in(payload, own[1] if own and own[0] == KIND_SUBREDDIT else None)


# ---------- youtube: related channels, and the channel behind a video ----------

_youtube_lock = threading.Lock()
_youtube_last_request = 0.0
_youtube_paused_until = 0.0


def _youtube_get(url: str, **kwargs) -> requests.Response:
    """A paced request to YouTube that backs off the moment it is refused."""
    global _youtube_last_request, _youtube_paused_until
    try:
        # the same verdict ingestion acts on: no requests while YouTube is down
        host_circuit.check("https://www.youtube.com/")
    except host_circuit.HostUnavailable as e:
        raise TryLater(str(e))
    with _youtube_lock:
        now = time.monotonic()
        if now < _youtube_paused_until:
            raise TryLater("YouTube lookups are paused after a rate limit")
        wait = _youtube_last_request + config.get_float(
            "DISCOVERY_YOUTUBE_REQUEST_INTERVAL_SECONDS"
        ) - now
        if wait > 0:
            time.sleep(wait)
        _youtube_last_request = time.monotonic()
    response = requests.get(url, timeout=15, **kwargs)
    if response.status_code == 429:
        with _youtube_lock:
            _youtube_paused_until = time.monotonic() + YOUTUBE_PAUSE_SECONDS
        logging.warning("YouTube rate limited a discovery lookup; pausing them for an hour")
        raise TryLater("YouTube answered HTTP 429")
    return response


def _walk_channels(node, found: Dict[str, str]) -> None:
    """Collect every channel a piece of YouTube's page data points at.

    The page's layout changes often, so this doesn't follow a path: anything
    that navigates to a channel (a ``browseId`` starting ``UC``) counts.
    """
    if len(found) >= MAX_CHANNELS_PER_ITEM:
        return
    if isinstance(node, dict):
        browse = node.get("browseEndpoint")
        if isinstance(browse, dict):
            channel_id = browse.get("browseId")
            if isinstance(channel_id, str) and _CHANNEL_ID_RE.match(channel_id):
                found.setdefault(channel_id, "")
        for value in node.values():
            _walk_channels(value, found)
    elif isinstance(node, list):
        for value in node:
            _walk_channels(value, found)


def related_channels_in(html: str) -> List[Mention]:
    """The channels of the videos a watch page lists as related."""
    match = _YT_INITIAL_DATA_RE.search(html or "")
    if not match:
        return []
    try:
        data = json.loads(match.group(1))
    except ValueError:
        return []
    related = (
        ((data.get("contents") or {}).get("twoColumnWatchNextResults") or {})
        .get("secondaryResults")
    )
    if not related:
        return []
    found: Dict[str, str] = {}
    _walk_channels(related, found)
    owner = _YT_OWNER_RE.search(html)
    if owner:
        found.pop(owner.group(1), None)
    return [
        (KIND_YOUTUBE_CHANNEL, channel_id, f"https://www.youtube.com/channel/{channel_id}")
        for channel_id in found
    ]


def youtube_related(video_id: str) -> List[Mention]:
    response = _youtube_get(
        f"https://www.youtube.com/watch?v={video_id}",
        headers={
            # the watch page is only served whole to something browser-like,
            # and the cookie answers the consent page shown to EU addresses
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0",
            "Accept-Language": "en-US,en;q=0.8",
            "Cookie": "SOCS=CAI; CONSENT=YES+1",
        },
    )
    if not response.ok:
        return []
    channels = related_channels_in(response.text)
    if not channels:
        logging.info(f"No related channels could be read from YouTube video {video_id}")
    return channels


def video_channel(video_id: str) -> Optional[Mention]:
    """The channel a video belongs to, from YouTube's oEmbed endpoint."""
    response = _youtube_get(
        "https://www.youtube.com/oembed",
        params={"url": f"https://www.youtube.com/watch?v={video_id}", "format": "json"},
        headers={"User-Agent": _user_agent()},
    )
    if not response.ok:
        return None  # private, deleted, or embedding disabled
    try:
        author_url = response.json().get("author_url") or ""
    except ValueError:
        return None
    mention = mention_for_url(author_url)
    if mention is None or mention[0] != KIND_YOUTUBE_CHANNEL:
        return None
    return mention


# ---------- storing ----------


def save_related(url_hash: str, origin: str, mentions: List[Mention]) -> None:
    """Add what a lookup found. A link the article itself carries keeps its row."""
    with get_db_con() as cur:
        for kind, target, example_url in mentions:
            cur.execute(
                "INSERT INTO item_mentions (item_url_hash, kind, target, example_url, origin) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (url_hash, kind, target, example_url[:2000], origin),
            )


def _mark(url_hash: str, column: str) -> None:
    assert column in ("reddit_related_at", "youtube_related_at")
    with get_db_con() as cur:
        cur.execute(f"UPDATE items SET {column} = NOW() WHERE url_hash = %s", (url_hash,))


# Upvoted articles not yet looked up, most recently upvoted first. Waits for
# the free reading of the article's own links, which the YouTube pass needs.
_PENDING_SQL = """
SELECT i.url_hash, i.url,
       ARRAY(SELECT m.target FROM item_mentions m
             WHERE m.item_url_hash = i.url_hash AND m.kind = 'youtube_video'
               AND m.origin = 'link') AS videos
FROM items i
JOIN (SELECT item_url_hash, MAX(score_date) AS voted_at FROM item_states
      WHERE score > 0 GROUP BY item_url_hash) v ON v.item_url_hash = i.url_hash
WHERE i.{column} IS NULL AND i.mentions_at IS NOT NULL
ORDER BY v.voted_at DESC NULLS LAST
LIMIT %s
"""


def _pending(column: str, limit: int) -> List[dict]:
    with get_db_con() as cur:
        cur.execute(_PENDING_SQL.format(column=column), (limit,))
        return [dict(r) for r in cur.fetchall()]


def reddit_pass(max_requests: int = REQUESTS_PER_PASS) -> int:
    """Ask reddit where else upvoted articles were posted. Returns requests made."""
    made = 0
    for row in _pending("reddit_related_at", BATCH_SIZE):
        if _reddit_lookup_url(row["url"]) is None:
            _mark(row["url_hash"], "reddit_related_at")
            continue
        if made >= max_requests:
            break
        made += 1
        try:
            mentions = reddit_discussions(row["url"]) or []
        except TryLater as e:
            logging.debug(f"Reddit discussions lookup stopped: {e}")
            break
        except requests.RequestException as e:
            logging.info(f"Reddit discussions lookup failed, will retry: {e}")
            break
        except Exception as e:
            logging.warning(f"Reddit discussions of {row['url']} unreadable: {e}")
            mentions = []
        save_related(row["url_hash"], ORIGIN_REDDIT_DISCUSSION, mentions)
        _mark(row["url_hash"], "reddit_related_at")
    return made


def youtube_pass(max_requests: int = REQUESTS_PER_PASS) -> int:
    """Look up related channels and the channels behind linked videos."""
    made = 0
    for row in _pending("youtube_related_at", BATCH_SIZE):
        own = mention_for_url(row["url"])
        own_video = own[1] if own and own[0] == KIND_YOUTUBE_VIDEO else None
        linked = [v for v in row["videos"] or [] if v != own_video]
        linked = linked[:MAX_VIDEO_LOOKUPS_PER_ITEM]
        needed = (1 if own_video else 0) + len(linked)
        if needed == 0:
            _mark(row["url_hash"], "youtube_related_at")
            continue
        if made + needed > max_requests and made > 0:
            break
        try:
            if own_video:
                made += 1
                save_related(
                    row["url_hash"], ORIGIN_YOUTUBE_RELATED, youtube_related(own_video)
                )
            for video in linked:
                made += 1
                channel = video_channel(video)
                if channel is not None:
                    save_related(row["url_hash"], ORIGIN_VIDEO_LINK, [channel])
        except TryLater as e:
            logging.debug(f"YouTube lookups stopped: {e}")
            break
        except requests.RequestException as e:
            logging.info(f"YouTube lookup failed, will retry: {e}")
            break
        except Exception as e:
            logging.warning(f"YouTube lookup for {row['url']} unreadable: {e}")
        _mark(row["url_hash"], "youtube_related_at")
    return made


def related_signals_job() -> None:
    """One small round of lookups for upvoted articles, each site on its own."""
    for name, run in (("reddit", reddit_pass), ("youtube", youtube_pass)):
        try:
            made = run()
            if made:
                logging.info(f"Related signals: {made} {name} lookup(s)")
        except Exception as e:
            logging.exception(f"Related signals ({name}) failed: {e}")
