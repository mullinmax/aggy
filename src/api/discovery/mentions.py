"""What an article links to: the places a new source could come from.

Every stored article is read once for the places it points at, and the result
is kept in ``item_mentions``. Nothing here makes a request: the article's own
URL, its stored body and its media entries are all aggy already has, so this
is pure parsing, and it runs as a background pass over articles that have not
been read yet (new ones and, on first deploy, the backlog).

What counts as a mention:

- the article's own URL, when it is not a page of the site it came through
  (a Hacker News or Reddit link post points at the article itself);
- every link and embedded frame in its body;
- every media entry's URL (a reddit link post's destination card).

Each link is named the way a source would be: a subreddit or reddit user, a
YouTube channel or video, a Bluesky account, or otherwise the site's host. The
suggestions engine weighs these per feed by how the articles that carry them
were voted on.
"""

import logging
import re
from typing import Iterable, List, Optional, Set, Tuple
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup

from db.base import get_db_con

KIND_DOMAIN = "domain"
KIND_SUBREDDIT = "subreddit"
KIND_REDDIT_USER = "reddit_user"
KIND_YOUTUBE_CHANNEL = "youtube_channel"
KIND_YOUTUBE_VIDEO = "youtube_video"
KIND_BLUESKY = "bluesky"

# How many articles one pass reads. Parsing is cheap; the batch only bounds
# how long one pass holds a connection.
BATCH_SIZE = 500
# An article body with hundreds of links is a link roundup or a page footer;
# past this many, the rest add noise rather than signal.
MAX_LINKS_PER_ITEM = 60

_REDDIT_HOSTS = {"reddit.com", "old.reddit.com", "new.reddit.com", "np.reddit.com"}
_YOUTUBE_HOSTS = {"youtube.com", "m.youtube.com", "music.youtube.com"}
_SUBREDDIT_RE = re.compile(r"^/r/([A-Za-z0-9_]{2,21})(?:/|$)")
_REDDIT_USER_RE = re.compile(r"^/(?:u|user)/([A-Za-z0-9_-]{3,20})(?:/|$)")
_YT_CHANNEL_RE = re.compile(r"^/channel/(UC[0-9A-Za-z_-]{22})(?:/|$)")
_YT_HANDLE_RE = re.compile(r"^/(@[\w.-]{3,30})(?:/|$)")
_YT_VIDEO_PATH_RE = re.compile(r"^/(?:embed|shorts|live)/([0-9A-Za-z_-]{11})(?:/|$)")
_YT_VIDEO_ID_RE = re.compile(r"^[0-9A-Za-z_-]{11}$")
_BSKY_PROFILE_RE = re.compile(r"^/profile/([^/]+)(?:/|$)")

# Hosts that are infrastructure rather than somewhere to follow: image and
# file hosts, link shorteners, share buttons, search, archives, shops. A link
# to one of these says nothing about what the reader likes to read.
_IGNORED_HOSTS = {
    "redd.it", "i.redd.it", "v.redd.it", "preview.redd.it", "external-preview.redd.it",
    "redditmedia.com", "redditstatic.com", "i.imgur.com", "imgur.com",
    "youtu.be", "i.ytimg.com", "ytimg.com", "ggpht.com", "googleusercontent.com",
    "gstatic.com", "googleapis.com", "google.com", "goo.gl", "g.co",
    "t.co", "bit.ly", "tinyurl.com", "ow.ly", "buff.ly", "lnkd.in", "dlvr.it",
    "feedburner.com", "feeds.feedburner.com", "feedproxy.google.com",
    "facebook.com", "fb.com", "instagram.com", "twitter.com", "x.com",
    "linkedin.com", "pinterest.com", "tiktok.com", "whatsapp.com", "t.me",
    "web.archive.org", "archive.org", "archive.ph", "archive.today", "archive.is",
    "amazon.com", "amzn.to", "ebay.com", "paypal.com", "patreon.com", "ko-fi.com",
    "buymeacoffee.com", "gravatar.com", "wp.com", "i0.wp.com", "i1.wp.com",
    "i2.wp.com", "s.w.org", "wordpress.org", "cloudflare.com", "cdn.jsdelivr.net",
    "unpkg.com", "doubleclick.net", "disqus.com", "creativecommons.org",
    "giphy.com", "media.giphy.com", "tenor.com", "gfycat.com", "streamable.com",
    "wikipedia.org", "en.wikipedia.org", "wikimedia.org", "upload.wikimedia.org",
    "news.ycombinator.com", "mailchi.mp", "list-manage.com", "substackcdn.com",
}
# Whole registrable domains to ignore, for CDNs with endless subdomains.
_IGNORED_SUFFIXES = (
    ".cloudfront.net", ".amazonaws.com", ".akamaihd.net", ".fbcdn.net",
    ".googleusercontent.com", ".wp.com", ".wikipedia.org", ".wikimedia.org",
    ".redd.it", ".imgur.com", ".list-manage.com",
)
# File types that are a download, not a page.
_FILE_EXT_RE = re.compile(
    r"\.(?:jpe?g|png|gif|webp|svg|bmp|mp4|webm|mov|mp3|m4a|wav|pdf|zip|gz|exe|dmg)$",
    re.IGNORECASE,
)

Mention = Tuple[str, str, str]  # (kind, target, example_url)


def _host(netloc: str) -> str:
    host = netloc.lower().split("@")[-1].split(":")[0].strip(".")
    for prefix in ("www.", "m.", "mobile.", "amp."):
        if host.startswith(prefix):
            host = host[len(prefix):]
    return host


def mention_for_url(url: str) -> Optional[Mention]:
    """Name the place one link points at, or None for a link to nowhere useful."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    host = _host(parts.netloc)
    path = parts.path or "/"
    if not host or "." not in host:
        return None

    if host in _REDDIT_HOSTS or host.endswith(".reddit.com"):
        match = _SUBREDDIT_RE.match(path)
        if match:
            return (KIND_SUBREDDIT, f"r/{match.group(1).lower()}", url)
        match = _REDDIT_USER_RE.match(path)
        if match and match.group(1).lower() not in ("automoderator", "deleted"):
            return (KIND_REDDIT_USER, f"u/{match.group(1).lower()}", url)
        return None

    if host in _YOUTUBE_HOSTS or host == "youtu.be":
        if host == "youtu.be":
            video = path.strip("/").split("/")[0]
            return (KIND_YOUTUBE_VIDEO, video, url) if _YT_VIDEO_ID_RE.match(video) else None
        match = _YT_CHANNEL_RE.match(path)
        if match:
            return (KIND_YOUTUBE_CHANNEL, match.group(1), url)
        match = _YT_HANDLE_RE.match(path)
        if match:
            return (KIND_YOUTUBE_CHANNEL, match.group(1).lower(), url)
        match = _YT_VIDEO_PATH_RE.match(path)
        if match:
            return (KIND_YOUTUBE_VIDEO, match.group(1), url)
        if path == "/watch":
            video = (parse_qs(parts.query).get("v") or [""])[0]
            if _YT_VIDEO_ID_RE.match(video):
                return (KIND_YOUTUBE_VIDEO, video, url)
        return None

    if host == "bsky.app":
        match = _BSKY_PROFILE_RE.match(path)
        return (KIND_BLUESKY, f"@{match.group(1).lower()}", url) if match else None

    if host in _IGNORED_HOSTS or host.endswith(_IGNORED_SUFFIXES):
        return None
    if _FILE_EXT_RE.search(path):
        return None
    return (KIND_DOMAIN, host, url)


def _links_in(html: Optional[str], base_url: str) -> List[str]:
    if not html or ("<a" not in html and "<iframe" not in html):
        return []
    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        return []
    links = []
    for tag in soup.find_all(["a", "iframe"]):
        value = tag.get("href") if tag.name == "a" else tag.get("src")
        if value and not value.startswith(("#", "mailto:", "javascript:")):
            links.append(urljoin(base_url, value))
        if len(links) >= MAX_LINKS_PER_ITEM:
            break
    return links


def extract_mentions(
    url: str,
    content: Optional[str],
    media: Optional[Iterable[dict]],
    source_hosts: Optional[Set[str]] = None,
) -> List[Mention]:
    """Every place this article points at, once each.

    ``source_hosts`` are the hosts of the sources that carry it: the article's
    own URL on one of those is the source itself, not a mention of somewhere
    new, while a link post's URL elsewhere (a Hacker News submission) is
    exactly the kind of mention this is for. Links in the body are kept even on the source's own host, since a
    subreddit linking to another subreddit is a real signal.
    """
    source_hosts = source_hosts or set()
    found = {}

    # Only the article's own URL as a site counts: a reddit post's URL names
    # its subreddit and a video's URL its channel, and those are the source
    # it came from, not somewhere new.
    own = mention_for_url(url)
    if own is not None and own[0] == KIND_DOMAIN and own[1] not in source_hosts:
        found[(own[0], own[1])] = own

    candidates = _links_in(content, url)
    for entry in media or []:
        if isinstance(entry, dict) and entry.get("type") in ("link", "embed", "stream"):
            if entry.get("url"):
                candidates.append(entry["url"])

    own_host = _host(urlsplit(url).netloc) if url else ""
    for link in candidates:
        mention = mention_for_url(link)
        if mention is None:
            continue
        # an article's links to its own site are navigation, not a mention
        if mention[0] == KIND_DOMAIN and mention[1] == own_host:
            continue
        found.setdefault((mention[0], mention[1]), mention)
    return list(found.values())


_PENDING_SQL = """
SELECT i.url_hash, i.url, i.content, i.media,
       ARRAY(SELECT DISTINCT s.url FROM source_items si
             JOIN sources s ON s.user_hash = si.user_hash
              AND s.feed_hash = si.feed_hash AND s.name_hash = si.source_hash
             WHERE si.item_url_hash = i.url_hash) AS source_urls
FROM items i
WHERE i.mentions_at IS NULL
ORDER BY i.created_at DESC
LIMIT %s
"""


def save_mentions(url_hash: str, mentions: List[Mention]) -> None:
    with get_db_con() as cur:
        # only what was read from the article itself: what a lookup found
        # elsewhere (discovery.related) did not change with its text
        cur.execute(
            "DELETE FROM item_mentions WHERE item_url_hash = %s AND origin = 'link'",
            (url_hash,),
        )
        for kind, target, example_url in mentions:
            cur.execute(
                "INSERT INTO item_mentions (item_url_hash, kind, target, example_url) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (url_hash, kind, target, example_url[:2000]),
            )
        cur.execute("UPDATE items SET mentions_at = NOW() WHERE url_hash = %s", (url_hash,))


def clear_mentions(url_hash: str) -> None:
    """Have the next pass read this article again (its content changed)."""
    with get_db_con() as cur:
        cur.execute("UPDATE items SET mentions_at = NULL WHERE url_hash = %s", (url_hash,))


def extract_mentions_job(batch_size: int = BATCH_SIZE) -> int:
    """Read the next batch of unread articles for mentions. Returns how many."""
    with get_db_con() as cur:
        cur.execute(_PENDING_SQL, (batch_size,))
        rows = cur.fetchall()
    for row in rows:
        try:
            source_hosts = {_host(urlsplit(u).netloc) for u in row["source_urls"] or []}
            mentions = extract_mentions(
                row["url"], row["content"], row["media"], source_hosts
            )
            save_mentions(row["url_hash"], mentions)
        except Exception as e:
            logging.error(f"Reading mentions of {row['url_hash'][:12]} failed: {e}")
            # marked as read anyway, so one bad article can't stall the pass
            with get_db_con() as cur:
                cur.execute(
                    "UPDATE items SET mentions_at = NOW() WHERE url_hash = %s",
                    (row["url_hash"],),
                )
    if rows:
        logging.info(f"Read {len(rows)} article(s) for mentions")
    return len(rows)
