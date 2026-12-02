"""Read reddit feeds through a Redlib instance.

Reddit switched off its public RSS feeds on 13 November 2026 and answers
logged-out ``.json`` requests with a 403, so there is no longer a way to read a
subreddit without an account. Redlib (the ``ghcr.io/nachtalb/redlib`` fork) can
still do it: given the ``reddit_session`` cookie of a throwaway account it reads
listings the way Reddit's own app does, keeps under the account's rate limit,
and serves the result as RSS at the same paths reddit used to
(``/r/{sub}/top.rss?t=day``, ``/user/{name}.rss``, ...).

Sources keep their reddit.com URLs. Only the fetch is redirected, and what
comes back is mapped onto reddit again: Redlib writes its own host into every
link and proxies every image through itself, and neither of those is reachable
from a reader's browser, nor would a Redlib link match the reddit link an item
was stored under before the shutdown.
"""

import re
from typing import Optional
from urllib.parse import urlparse, urlunparse

from config import config

REDDIT_ORIGIN = "https://www.reddit.com"

# Redlib's media proxy routes, mapped back to the reddit hosts they stand in
# for. Anything else on the Redlib host is a page and goes to www.reddit.com.
_MEDIA_ROUTES = (
    (re.compile(r"^/img/(.+)$"), r"https://i.redd.it/\1"),
    (re.compile(r"^/preview/pre/(.+)$"), r"https://preview.redd.it/\1"),
    (
        re.compile(r"^/preview/external-pre/(.+)$"),
        r"https://external-preview.redd.it/\1",
    ),
    (re.compile(r"^/thumb/([^/]+)/(.+)$"), r"https://\1.thumbs.redditmedia.com/\2"),
    (re.compile(r"^/emoji/(.+)$"), r"https://emoji.redditmedia.com/\1"),
    (re.compile(r"^/style/(.+)$"), r"https://styles.redditmedia.com/\1"),
)


def base_url() -> Optional[str]:
    """Where Redlib answers, or None when it isn't configured."""
    host = config.get("REDLIB_HOST", None)
    if not host:
        return None
    return f"http://{host}:{config.get('REDLIB_PORT')}"


def feed_url(reddit_url: str, base: str) -> str:
    """The Redlib URL serving the same feed as a reddit.com RSS URL.

    Reddit accepted ``/r/x/top/.rss`` as well as ``/r/x/top.rss``; Redlib only
    routes the second form, so the slash before ``.rss`` is dropped.
    """
    parsed = urlparse(reddit_url)
    path = re.sub(r"/+\.rss$", ".rss", parsed.path) or "/"
    if not path.endswith(".rss"):
        path = path.rstrip("/") + ".rss"
    target = urlparse(base)
    return urlunparse((target.scheme, target.netloc, path, "", parsed.query, ""))


def _to_reddit(path: str) -> str:
    for pattern, replacement in _MEDIA_ROUTES:
        if pattern.match(path):
            return pattern.sub(replacement, path)
    return REDDIT_ORIGIN + path


def to_reddit(text: Optional[str], base: str) -> Optional[str]:
    """Rewrite every Redlib URL in ``text`` (a link or an HTML body) to the
    reddit URL it stands for."""
    if not text:
        return text
    origin = re.escape(base.rstrip("/"))
    text = re.sub(
        origin + r"(/[^\s\"'<>]*)",
        lambda match: _to_reddit(match.group(1)),
        text,
    )
    # Without its public URL set Redlib writes root-relative paths, which a
    # reader's browser would resolve against aggy.
    return re.sub(
        r"""((?:src|href)=["'])(/[^/"'][^"']*)""",
        lambda match: match.group(1) + _to_reddit(match.group(2)),
        text,
    )


def link_to_reddit(link: Optional[str], base: str) -> Optional[str]:
    """A single entry link. Redlib writes a bare path when its public URL isn't
    set, so a relative link is taken to be one of its pages too."""
    if link and link.startswith("/"):
        return _to_reddit(link)
    return to_reddit(link, base)
