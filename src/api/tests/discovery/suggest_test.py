"""Suggesting sources: each feed judged on its own, and the routes."""

import uuid
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from db.base import get_db_con
from db.feed import Feed
from db.item import ItemStrict
from db.item_state import ItemState
from db.source import Source
from discovery import suggest
from discovery.mentions import extract_mentions_job
from ranking.models import ItemFeatures
from route_models.extension import SourceOption
from tests.testing_utils import build_api_request_args

DIM = 8
RNG = np.random.default_rng(7)


def _vector(axis: int, sign: float = 1.0) -> list:
    v = RNG.normal(0, 0.15, DIM)
    v[axis] += sign
    return v.tolist()


def _feed(user, name) -> Feed:
    feed = Feed(user_hash=user.name_hash, name=name)
    feed.create()
    return feed


def _source(feed: Feed, name: str, url: str) -> Source:
    source = Source(user_hash=feed.user_hash, feed_hash=feed.name_hash, name=name, url=url)
    feed.add_source(source)
    return source


def _item(feed, source, vector, vote=None, content="") -> ItemStrict:
    item = ItemStrict(
        url=f"https://{source.name}.example.com/{uuid.uuid4()}",
        title="An article",
        domain="example.com",
        excerpt="",
        content=content,
        date_published=datetime.now(timezone.utc) - timedelta(days=float(RNG.uniform(1, 30))),
        embeddings={"test": vector},
    )
    item.create()
    source.add_items(item)
    feed.add_items(item)
    if vote is not None:
        ItemState(
            item_url_hash=item.url_hash,
            user_hash=feed.user_hash,
            feed_hash=feed.name_hash,
            score=vote,
            score_date=datetime.now(timezone.utc),
        ).create()
    return item


def _train(feed, source, axis, link=None, n=16):
    """Upvotes along `axis`, downvotes against it; upvoted ones carry `link`."""
    for i in range(n):
        up = i % 2 == 0
        content = f'<a href="{link}">x</a>' if (up and link) else ""
        _item(feed, source, _vector(axis, 1 if up else -1), vote=1 if up else -1, content=content)


def _sample(axis, sign=1.0, n=10, tilt=None):
    def vector():
        v = np.asarray(_vector(axis, sign))
        if tilt is not None:
            v[tilt[0]] += tilt[1]
        return v

    return [
        ItemFeatures(
            url_hash=str(uuid.uuid4()),
            embedding=vector(),
            date_published=datetime.now(timezone.utc) - timedelta(days=float(RNG.uniform(1, 30))),
        )
        for i in range(n)
    ]


@pytest.fixture
def two_feeds(existing_user, monkeypatch):
    tech = _feed(existing_user, "Tech")
    cooking = _feed(existing_user, "Cooking")
    tech_src = _source(tech, "techsite", "https://techsite.example.com/feed")
    cook_src = _source(cooking, "cooksite", "https://cooksite.example.com/feed")
    # tech upvotes axis 0 and links to three places; cooking upvotes axis 1
    _train(tech, tech_src, 0, link="https://www.reddit.com/r/homelab/")
    _train(tech, tech_src, 0, link="https://gadgets.example.org/a", n=6)
    _train(tech, tech_src, 0, link="https://recipes.example.net/a", n=6)
    _train(tech, tech_src, 0, link="https://servers.example.org/a", n=6)
    _train(cooking, cook_src, 1)
    extract_mentions_job()

    samples = {
        "subreddit:r/homelab": _sample(0),       # fits tech
        "domain:servers.example.org": _sample(0),  # so does this
        "domain:gadgets.example.org": _sample(0, -1, tilt=(1, -1)),  # nobody likes it
        # about cooking: fits cooking, not tech
        "domain:recipes.example.net": _sample(1),
    }

    def resolve(kind, target, example_url):
        return SourceOption(
            strategy="rss", label="Subscribe", reason="test", confidence="high",
            suggested_source_name=target, feed_url=f"https://{uuid.uuid4()}.example.com/rss",
        )

    current = {}
    monkeypatch.setattr(suggest, "resolve", lambda k, t, u: (current.update(key=f"{k}:{t}"), resolve(k, t, u))[1])
    monkeypatch.setattr(suggest, "fetch_sample", lambda source: samples[current["key"]])
    monkeypatch.setattr(suggest, "MIN_VOTES", 6)
    return tech, cooking


def _statuses(feed) -> dict:
    with get_db_con() as cur:
        cur.execute(
            "SELECT candidate_key, status FROM source_suggestions WHERE feed_hash = %s",
            (feed.name_hash,),
        )
        return {r["candidate_key"]: r["status"] for r in cur.fetchall()}


def test_each_feed_is_judged_on_its_own(two_feeds, existing_user):
    tech, cooking = two_feeds
    suggest.suggest_for_user(existing_user.name_hash)

    tech_status = _statuses(tech)
    assert tech_status["subreddit:r/homelab"] == suggest.STATUS_SUGGESTED
    assert tech_status["domain:gadgets.example.org"] == suggest.STATUS_NOT_A_FIT
    # it would suit cooking, but cooking's articles never pointed at it:
    # not a fit here, and not passed along
    assert tech_status["domain:recipes.example.net"] == suggest.STATUS_NOT_A_FIT
    # nothing reaches a feed from another feed: not what tech found, and not
    # the sources tech follows
    assert _statuses(cooking) == {}
    assert not any(k.startswith("source:") for k in tech_status)


def test_a_source_followed_in_another_feed_can_still_be_found_here(two_feeds, existing_user):
    tech, cooking = two_feeds
    _source(cooking, "r/homelab", "https://www.reddit.com/r/homelab/top/.rss?t=day")
    suggest.suggest_for_user(existing_user.name_hash, only_feed_hash=tech.name_hash)
    # what cooking follows is cooking's business
    assert _statuses(tech)["subreddit:r/homelab"] == suggest.STATUS_SUGGESTED


def test_one_upvoted_article_and_one_good_post_are_enough(existing_user, monkeypatch):
    monkeypatch.setattr(suggest, "MIN_VOTES", 6)
    feed = _feed(existing_user, "Tech")
    src = _source(feed, "techsite", "https://techsite.example.com/feed")
    _train(feed, src, 0, n=32)
    _item(feed, src, _vector(0), vote=1, content='<a href="https://once.example.org/a">x</a>')
    extract_mentions_job()
    monkeypatch.setattr(
        suggest, "resolve",
        lambda k, t, u: SourceOption(
            strategy="rss", label="x", reason="x", confidence="high",
            suggested_source_name=t, feed_url="https://once.example.org/rss",
        ),
    )
    # one post in ten is the feed's kind of thing
    monkeypatch.setattr(
        suggest, "fetch_sample", lambda source: _sample(0, -1, n=9) + _sample(0, n=1)
    )
    suggest.suggest_for_user(existing_user.name_hash)
    with get_db_con() as cur:
        cur.execute(
            "SELECT status, sample_hits, sample_size, best_percent FROM source_suggestions "
            "WHERE candidate_key = 'domain:once.example.org'"
        )
        row = cur.fetchone()
    assert row["status"] == suggest.STATUS_SUGGESTED
    assert row["sample_size"] == 10 and row["sample_hits"] == 1
    assert row["best_percent"] > suggest.MIN_BEST_PERCENT


def test_a_feed_without_enough_votes_gets_nothing(existing_user):
    feed = _feed(existing_user, "Quiet")
    src = _source(feed, "quietsite", "https://quietsite.example.com/feed")
    _train(feed, src, 0, link="https://www.reddit.com/r/homelab/", n=4)
    extract_mentions_job()
    report = suggest.suggest_for_user(existing_user.name_hash)
    assert report.checked == 0


def test_answers_are_final_and_dismissed_never_returns(two_feeds, existing_user, client, token, monkeypatch):
    tech, _ = two_feeds
    monkeypatch.setattr("routers.suggestion.ingest_source_now", lambda s: None)
    suggest.suggest_for_user(existing_user.name_hash, only_feed_hash=tech.name_hash)

    params = {"feed_name_hash": tech.name_hash}
    body = client.get(**build_api_request_args(path="/suggestion/list", token=token, params=params)).json()
    keys = [s["candidate_key"] for s in body["suggestions"]]
    assert sorted(keys) == ["domain:servers.example.org", "subreddit:r/homelab"]
    shown = next(s for s in body["suggestions"] if s["candidate_key"] == "subreddit:r/homelab")
    assert shown["sample_size"] == 10 and shown["best_percent"] >= 50
    assert "upvoted" in shown["why"]
    assert body["votes"] >= 6

    response = client.post(**build_api_request_args(
        path="/suggestion/add", token=token,
        params={**params, "candidate_key": "subreddit:r/homelab"},
    ))
    assert response.status_code == 200
    assert any(s.name == "r/homelab" for s in tech.sources)

    # re-checking never overwrites an answer
    with get_db_con() as cur:
        cur.execute("UPDATE source_suggestions SET checked_at = NOW() - interval '60 days'")
    suggest.suggest_for_user(existing_user.name_hash, only_feed_hash=tech.name_hash)
    assert _statuses(tech)["subreddit:r/homelab"] == suggest.STATUS_ADDED

    # dismissing: hidden from the list for good
    cparams = {**params, "candidate_key": "domain:servers.example.org"}
    assert client.post(**build_api_request_args(path="/suggestion/dismiss", token=token, params=cparams)).status_code == 200
    body = client.get(**build_api_request_args(path="/suggestion/list", token=token, params=params)).json()
    assert body["suggestions"] == []
    # and a second answer to the same suggestion is a 404
    assert client.post(**build_api_request_args(path="/suggestion/dismiss", token=token, params=cparams)).status_code == 404


def test_why_names_how_the_source_was_found():
    from routers.suggestion import _why

    def why(origins, ups=2):
        return _why({"kind": "subreddit", "evidence": {"ups": ups, "origins": origins}})

    assert why(["link"]) == "Linked from 2 articles you upvoted."
    assert why(["reddit_discussion"]) == "2 articles you upvoted were also posted there."
    assert why(["youtube_related"], ups=1) == "YouTube shows it next to 1 video you upvoted."
    assert why(["video_link"]) == "Its videos appear in 2 articles you upvoted."
    assert why(["link", "reddit_discussion"]) == "Connected to 2 articles you upvoted."
    assert why(None) == "Linked from 2 articles you upvoted."


def test_a_mention_that_resolves_to_a_followed_channel_is_not_suggested(two_feeds, existing_user, monkeypatch):
    tech, _ = two_feeds
    channel = "UC" + "c" * 22
    _source(tech, "maker", f"https://www.youtube.com/feeds/videos.xml?channel_id={channel}")
    # r/homelab "resolves" to that channel, the way a handle resolves to an id
    monkeypatch.setattr(
        suggest, "resolve",
        lambda k, t, u: SourceOption(
            strategy="rss", label="x", reason="x", confidence="high",
            suggested_source_name=t,
            feed_url=f"https://www.youtube.com/feeds/videos.xml?channel_id={channel}",
        ),
    )
    suggest.suggest_for_user(existing_user.name_hash, only_feed_hash=tech.name_hash)
    assert _statuses(tech)["subreddit:r/homelab"] == suggest.STATUS_UNRESOLVABLE


def test_the_best_three_are_shown_ranked_by_their_best_post(existing_user, client, token):
    feed = _feed(existing_user, "Tech")
    for name, percent in (("low", 55.0), ("top", 99.0), ("mid", 80.0), ("high", 90.0)):
        suggest._save(
            feed.name_hash, existing_user.name_hash, f"domain:{name}.example.org", "domain",
            name, suggest.STATUS_SUGGESTED, evidence={"ups": 1, "best_title": f"{name} post"},
            hits=1, sample_size=10, best_percent=percent,
        )
    params = {"feed_name_hash": feed.name_hash}

    def listed():
        body = client.get(**build_api_request_args(path="/suggestion/list", token=token, params=params)).json()
        return [s["label"] for s in body["suggestions"]], body["total"], body["suggestions"]

    labels, total, shown = listed()
    assert labels == ["top", "high", "mid"] and total == 4
    assert shown[0]["best_percent"] == 99 and shown[0]["best_title"] == "top post"
    # answering one brings up the next
    client.post(**build_api_request_args(
        path="/suggestion/dismiss", token=token,
        params={**params, "candidate_key": "domain:top.example.org"},
    ))
    labels, total, _ = listed()
    assert labels == ["high", "mid", "low"] and total == 3


def test_a_post_unlike_the_feed_never_counts_as_the_best(two_feeds, existing_user):
    tech, _ = two_feeds
    judge = suggest.build_judge(tech)
    verdict = judge.judge(_sample(1))  # cooking posts, judged by tech
    assert verdict.best_percent <= suggest.MIN_BEST_PERCENT and verdict.hits == 0
    verdict = judge.judge(_sample(1, n=9) + _sample(0, n=1))
    assert verdict.best_index == 9 and verdict.best_percent > suggest.MIN_BEST_PERCENT
