"""Signals that cost a request: reddit's other discussions and YouTube."""

import json
import uuid
from datetime import datetime, timezone

import pytest
import requests

from db.base import get_db_con
from db.feed import Feed
from db.item import ItemStrict
from db.item_state import ItemState
from discovery import related
from discovery.mentions import (
    KIND_SUBREDDIT,
    KIND_YOUTUBE_CHANNEL,
    extract_mentions_job,
    save_mentions,
)
from ingest import host_circuit

CHANNEL_A = "UC" + "a" * 22
CHANNEL_B = "UC" + "b" * 22
OWNER = "UC" + "o" * 22


class _Response:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self.ok = 200 <= status < 300
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


def _post(subreddit, score=50, **extra):
    return {
        "kind": "t3",
        "data": {
            "subreddit": subreddit,
            "score": score,
            "permalink": f"/r/{subreddit}/comments/abc/x/",
            **extra,
        },
    }


def _listing(*posts):
    return {"kind": "Listing", "data": {"children": list(posts)}}


def _item(user, url=None, content="", vote=1) -> ItemStrict:
    item = ItemStrict(
        url=url or f"https://site.example.com/{uuid.uuid4()}",
        title="An article",
        domain="example.com",
        excerpt="",
        content=content,
        date_published=datetime.now(timezone.utc),
    )
    item.create()
    feed = Feed(user_hash=user.name_hash, name="Feed")
    if not feed.exists():
        feed.create()
    feed.add_items(item)
    if vote is not None:
        ItemState(
            item_url_hash=item.url_hash,
            user_hash=user.name_hash,
            feed_hash=feed.name_hash,
            score=vote,
            score_date=datetime.now(timezone.utc),
        ).create()
    return item


def _mentions(item) -> dict:
    with get_db_con() as cur:
        cur.execute(
            "SELECT kind, target, origin FROM item_mentions WHERE item_url_hash = %s",
            (item.url_hash,),
        )
        return {(r["kind"], r["target"]): r["origin"] for r in cur.fetchall()}


def _done(item, column) -> bool:
    with get_db_con() as cur:
        cur.execute(f"SELECT {column} AS at FROM items WHERE url_hash = %s", (item.url_hash,))
        return cur.fetchone()["at"] is not None


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    host_circuit.reset()
    monkeypatch.setattr(related, "_youtube_paused_until", 0.0)
    monkeypatch.setattr(related, "_youtube_last_request", 0.0)
    monkeypatch.setattr(related.time, "sleep", lambda s: None)


def test_subreddits_in_skips_noise():
    payload = [
        _listing(_post("Original")),
        _listing(
            _post("SelfHosted"),
            _post("selfhosted"),          # once per subreddit
            _post("ignored", score=1),    # nobody there cared
            _post("nsfwplace", over_18=True),
            _post("u_someone", subreddit_type="user"),
        ),
    ]
    found = related.subreddits_in(payload, own_subreddit="r/original")
    assert [(m[0], m[1]) for m in found] == [(KIND_SUBREDDIT, "r/selfhosted")]


def test_reddit_lookup_urls():
    post = "https://www.reddit.com/r/Tech/comments/1AbC2/some_title/?utm_source=share"
    assert related._reddit_lookup_url(post)[0] == "https://www.reddit.com/duplicates/1abc2.json"
    url, params = related._reddit_lookup_url("https://site.example.com/a")
    assert url == "https://www.reddit.com/api/info.json" and params["url"] == "https://site.example.com/a"
    # a subreddit page or an image is not an article anyone discusses
    assert related._reddit_lookup_url("https://www.reddit.com/r/tech/") is None
    assert related._reddit_lookup_url("https://i.redd.it/x.jpg") is None


def test_reddit_pass_only_asks_about_upvoted_articles(existing_user, monkeypatch):
    liked = _item(existing_user)
    disliked = _item(existing_user, vote=-1)
    unvoted = _item(existing_user, vote=None)
    extract_mentions_job()
    asked = []

    def fake_get(url, **kwargs):
        asked.append(kwargs["params"].get("url"))
        return _Response(payload=_listing(_post("homelab"), _post("selfhosted")))

    monkeypatch.setattr(related, "reddit_get", fake_get)
    assert related.reddit_pass() == 1
    assert asked == [str(liked.url)]
    found = {k: v for k, v in _mentions(liked).items() if v != "link"}
    assert found == {
        (KIND_SUBREDDIT, "r/homelab"): "reddit_discussion",
        (KIND_SUBREDDIT, "r/selfhosted"): "reddit_discussion",
    }
    assert _done(liked, "reddit_related_at")
    assert not _done(disliked, "reddit_related_at") and not _done(unvoted, "reddit_related_at")
    # asked once, never again
    assert related.reddit_pass() == 0


@pytest.mark.parametrize("status", [429, 403])
def test_reddit_refusal_stops_the_pass_and_keeps_articles_pending(existing_user, monkeypatch, status):
    items = [_item(existing_user) for _ in range(3)]
    extract_mentions_job()
    calls = []
    monkeypatch.setattr(
        related, "reddit_get", lambda url, **kw: (calls.append(url), _Response(status=status))[1]
    )
    related.reddit_pass()
    assert len(calls) == 1
    assert not any(_done(i, "reddit_related_at") for i in items)


def test_reddit_open_circuit_costs_no_request(existing_user, monkeypatch):
    item = _item(existing_user)
    extract_mentions_job()

    def blocked(url, **kw):
        raise related.RedditBlocked("blocked")

    monkeypatch.setattr(related, "reddit_get", blocked)
    related.reddit_pass()
    assert not _done(item, "reddit_related_at")


def test_reddit_pass_respects_its_request_budget(existing_user, monkeypatch):
    for _ in range(4):
        _item(existing_user)
    extract_mentions_job()
    monkeypatch.setattr(related, "reddit_get", lambda url, **kw: _Response(payload=_listing()))
    assert related.reddit_pass(max_requests=2) == 2
    assert related.reddit_pass(max_requests=5) == 2


def test_reddit_requests_go_through_the_shared_throttle():
    from ingest import reddit_rate_limit

    assert related.reddit_get is reddit_rate_limit.reddit_get


def _watch_page(*channel_ids):
    results = [
        {
            "compactVideoRenderer": {
                "videoId": "x" * 11,
                "longBylineText": {
                    "runs": [
                        {
                            "text": "A channel",
                            "navigationEndpoint": {"browseEndpoint": {"browseId": cid}},
                        }
                    ]
                },
            }
        }
        for cid in channel_ids
    ]
    data = {
        "contents": {
            "twoColumnWatchNextResults": {
                # the video's own channel, outside the related list
                "results": {"browseEndpoint": {"browseId": "UC" + "z" * 22}},
                "secondaryResults": {"secondaryResults": {"results": results}},
            }
        }
    }
    player = {"videoDetails": {"videoId": "v", "channelId": OWNER}}
    return (
        f"<html><script>var ytInitialPlayerResponse = {json.dumps(player, separators=(',', ':'))};</script>"
        f"<script>var ytInitialData = {json.dumps(data)};</script></html>"
    )


def test_related_channels_in_reads_only_the_related_list():
    found = related.related_channels_in(_watch_page(CHANNEL_A, CHANNEL_B, CHANNEL_A, OWNER))
    assert [m[1] for m in found] == [CHANNEL_A, CHANNEL_B]
    assert all(m[0] == KIND_YOUTUBE_CHANNEL for m in found)
    assert related.related_channels_in("<html>consent page</html>") == []


def test_youtube_pass_related_and_linked_videos(existing_user, monkeypatch):
    video = _item(existing_user, url="https://www.youtube.com/watch?v=aaaaaaaaaaa")
    article = _item(
        existing_user, content='<a href="https://www.youtube.com/watch?v=bbbbbbbbbbb">watch</a>'
    )
    plain = _item(existing_user)
    extract_mentions_job()
    asked = []

    def fake_get(url, **kwargs):
        asked.append(url)
        if "oembed" in url:
            return _Response(payload={"author_url": "https://www.youtube.com/@SomeMaker"})
        return _Response(text=_watch_page(CHANNEL_A))

    monkeypatch.setattr(related.requests, "get", fake_get)
    assert related.youtube_pass() == 2
    assert _mentions(video)[(KIND_YOUTUBE_CHANNEL, CHANNEL_A)] == "youtube_related"
    assert _mentions(article)[(KIND_YOUTUBE_CHANNEL, "@somemaker")] == "video_link"
    # nothing to ask about a plain article, and it is not looked at again
    assert all(_done(i, "youtube_related_at") for i in (video, article, plain))
    assert related.youtube_pass() == 0


def test_youtube_429_pauses_lookups(existing_user, monkeypatch):
    first = _item(existing_user, url="https://www.youtube.com/watch?v=aaaaaaaaaaa")
    _item(existing_user, url="https://www.youtube.com/watch?v=ccccccccccc")
    extract_mentions_job()
    calls = []
    monkeypatch.setattr(
        related.requests, "get", lambda url, **kw: (calls.append(url), _Response(status=429))[1]
    )
    related.youtube_pass()
    related.youtube_pass()
    assert len(calls) == 1  # the pause holds across passes
    assert not _done(first, "youtube_related_at")


def test_youtube_waits_while_the_site_circuit_is_open(existing_user, monkeypatch):
    item = _item(existing_user, url="https://www.youtube.com/watch?v=aaaaaaaaaaa")
    extract_mentions_job()
    for _ in range(50):
        host_circuit.record_failure("https://www.youtube.com/feeds/videos.xml")
    calls = []
    monkeypatch.setattr(related.requests, "get", lambda url, **kw: calls.append(url))
    related.youtube_pass()
    assert calls == [] and not _done(item, "youtube_related_at")


def test_youtube_requests_are_spaced(monkeypatch):
    slept = []
    monkeypatch.setattr(related.time, "sleep", slept.append)
    monkeypatch.setattr(related.requests, "get", lambda url, **kw: _Response(payload={}))
    related._youtube_get("https://www.youtube.com/oembed")
    related._youtube_get("https://www.youtube.com/oembed")
    assert len(slept) == 1 and 4 < slept[0] <= 5


def test_rereading_an_article_keeps_what_lookups_found(existing_user):
    item = _item(existing_user)
    save_mentions(item.url_hash, [("domain", "linked.example.org", "https://linked.example.org/")])
    related.save_related(
        item.url_hash, "reddit_discussion", [(KIND_SUBREDDIT, "r/homelab", "https://www.reddit.com/r/homelab/")]
    )
    save_mentions(item.url_hash, [])
    assert _mentions(item) == {(KIND_SUBREDDIT, "r/homelab"): "reddit_discussion"}
