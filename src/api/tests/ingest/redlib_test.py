"""Reading reddit sources through Redlib after reddit ended its RSS feeds."""

import pytest

from config import config
from db.source import Source
from ingest import redlib
from ingest.backends import rss as rss_backend
from ingest.errors import FeedRetired, IngestError

BASE = "http://aggy-redlib:8080"

FEED = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
<channel>
  <title>r/DnD</title>
  <link>{BASE}/r/DnD/top</link>
  <item>
    <title>My homebrew map</title>
    <link>{BASE}/r/DnD/comments/abc123/my_homebrew_map/</link>
    <guid isPermaLink="true">{BASE}/r/DnD/comments/abc123/my_homebrew_map/</guid>
    <author>someone</author>
    <pubDate>Tue, 01 Dec 2026 12:00:00 +0000</pubDate>
    <enclosure url="{BASE}/preview/pre/map.png?width=640&amp;s=xyz" length="0" type="image/png"/>
    <content:encoded><![CDATA[<img src="{BASE}/img/map.png"><p>Look at <a href="/r/DnD/comments/zzz/other/">this</a></p>]]></content:encoded>
  </item>
</channel>
</rss>"""


class _Response:
    def __init__(self, status_code, text, content_type="application/rss+xml"):
        self.status_code = status_code
        self.text = text
        self.content = text.encode()
        self.headers = {"Content-Type": content_type}


@pytest.fixture
def with_redlib():
    config.set("REDLIB_HOST", "aggy-redlib")
    yield
    config.config.pop("REDLIB_HOST", None)


def _reddit_source(url="https://www.reddit.com/r/DnD/top.rss?t=day"):
    return Source(user_hash="user", feed_hash="feed", name="r/DnD", url=url)


@pytest.mark.parametrize(
    "reddit_url, expected",
    [
        (
            "https://www.reddit.com/r/DnD/top.rss?t=day",
            f"{BASE}/r/DnD/top.rss?t=day",
        ),
        (
            "https://www.reddit.com/r/DnD/top/.rss?t=week",
            f"{BASE}/r/DnD/top.rss?t=week",
        ),
        ("https://reddit.com/r/DnD/.rss", f"{BASE}/r/DnD.rss"),
        (
            "https://www.reddit.com/user/spez/submitted.rss",
            f"{BASE}/user/spez/submitted.rss",
        ),
        ("https://www.reddit.com/r/DnD", f"{BASE}/r/DnD.rss"),
    ],
)
def test_feed_url_maps_reddit_paths_onto_redlib(reddit_url, expected):
    assert redlib.feed_url(reddit_url, BASE) == expected


@pytest.mark.parametrize(
    "link, expected",
    [
        (
            f"{BASE}/r/DnD/comments/abc/x/",
            "https://www.reddit.com/r/DnD/comments/abc/x/",
        ),
        ("/r/DnD/comments/abc/x/", "https://www.reddit.com/r/DnD/comments/abc/x/"),
        (f"{BASE}/img/a.jpg", "https://i.redd.it/a.jpg"),
        (f"{BASE}/preview/pre/a.jpg?s=1", "https://preview.redd.it/a.jpg?s=1"),
        (
            f"{BASE}/preview/external-pre/a.jpg",
            "https://external-preview.redd.it/a.jpg",
        ),
        (f"{BASE}/thumb/b/a.jpg", "https://b.thumbs.redditmedia.com/a.jpg"),
        ("https://example.com/article", "https://example.com/article"),
    ],
)
def test_links_point_back_at_reddit(link, expected):
    assert redlib.link_to_reddit(link, BASE) == expected


def test_reddit_sources_are_read_through_redlib(monkeypatch, with_redlib):
    requested = []

    def fake_get(url, **kwargs):
        requested.append(url)
        return _Response(200, FEED)

    def reddit_must_not_be_called(*a, **kw):
        raise AssertionError("reddit.com was fetched directly")

    monkeypatch.setattr(rss_backend.requests, "get", fake_get)
    monkeypatch.setattr(rss_backend, "reddit_get", reddit_must_not_be_called)

    items = rss_backend.fetch_items(_reddit_source())

    assert requested == [f"{BASE}/r/DnD/top.rss?t=day"]
    [item] = items
    assert (
        str(item.url) == "https://www.reddit.com/r/DnD/comments/abc123/my_homebrew_map/"
    )
    assert item.domain == "www.reddit.com"
    assert item.media == [
        {"type": "image", "url": "https://preview.redd.it/map.png?width=640&s=xyz"}
    ]
    assert "aggy-redlib" not in item.content
    assert 'src="https://i.redd.it/map.png"' in item.content
    assert 'href="https://www.reddit.com/r/DnD/comments/zzz/other/"' in item.content


def test_a_redlib_failure_points_at_the_cookie(monkeypatch, with_redlib):
    monkeypatch.setattr(
        rss_backend.requests,
        "get",
        lambda *a, **kw: _Response(403, "Reddit refused the request", "text/plain"),
    )

    with pytest.raises(IngestError, match="REDDIT_SESSION_COOKIE") as failure:
        rss_backend.fetch_items(_reddit_source())
    assert not isinstance(failure.value, FeedRetired)
    assert "Reddit refused the request" in str(failure.value)


def test_other_sources_never_go_through_redlib(monkeypatch, with_redlib):
    requested = []

    def fake_get(url, **kwargs):
        requested.append(url)
        return _Response(200, FEED)

    monkeypatch.setattr(rss_backend.requests, "get", fake_get)

    rss_backend.fetch_items(
        Source(user_hash="u", feed_hash="f", name="x", url="https://example.com/feed")
    )
    assert requested == ["https://example.com/feed"]
