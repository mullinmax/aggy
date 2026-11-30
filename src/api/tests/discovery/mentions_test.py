"""Reading articles for what they link to."""

import uuid

import pytest

from db.base import get_db_con
from db.item import ItemStrict
from discovery.mentions import (
    KIND_BLUESKY,
    KIND_DOMAIN,
    KIND_REDDIT_USER,
    KIND_SUBREDDIT,
    KIND_YOUTUBE_CHANNEL,
    KIND_YOUTUBE_VIDEO,
    clear_mentions,
    extract_mentions,
    extract_mentions_job,
    mention_for_url,
)


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://www.reddit.com/r/SelfHosted/comments/abc/x/", (KIND_SUBREDDIT, "r/selfhosted")),
        ("https://old.reddit.com/user/Someone_1", (KIND_REDDIT_USER, "u/someone_1")),
        ("https://www.youtube.com/channel/UCabcdefghijklmnopqrstuv", (KIND_YOUTUBE_CHANNEL, "UCabcdefghijklmnopqrstuv")),
        ("https://youtube.com/@TechChannel/videos", (KIND_YOUTUBE_CHANNEL, "@techchannel")),
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=10", (KIND_YOUTUBE_VIDEO, "dQw4w9WgXcQ")),
        ("https://youtu.be/dQw4w9WgXcQ", (KIND_YOUTUBE_VIDEO, "dQw4w9WgXcQ")),
        ("https://www.youtube.com/embed/dQw4w9WgXcQ", (KIND_YOUTUBE_VIDEO, "dQw4w9WgXcQ")),
        ("https://bsky.app/profile/someone.bsky.social", (KIND_BLUESKY, "@someone.bsky.social")),
        ("https://www.example.com/post/1", (KIND_DOMAIN, "example.com")),
        ("https://blog.example.com/post/1", (KIND_DOMAIN, "blog.example.com")),
    ],
)
def test_mention_for_url(url, expected):
    assert mention_for_url(url)[:2] == expected


@pytest.mark.parametrize(
    "url",
    [
        "mailto:x@example.com",
        "https://i.redd.it/abc.jpg",
        "https://t.co/xyz",
        "https://example.com/report.pdf",
        "https://www.reddit.com/",
        "https://foo.cloudfront.net/x",
        "https://en.wikipedia.org/wiki/Thing",
        "not a url",
    ],
)
def test_links_to_nowhere_useful_are_dropped(url):
    assert mention_for_url(url) is None


def test_extract_from_body_and_media():
    content = (
        '<p>See <a href="https://other.example.org/a">this</a>, '
        '<a href="/about">our about page</a>, '
        '<a href="https://other.example.org/b">again</a> and '
        '<iframe src="https://www.youtube.com/embed/dQw4w9WgXcQ"></iframe></p>'
    )
    media = [{"type": "link", "url": "https://www.reddit.com/r/homelab/"}]
    found = {
        (k, t)
        for k, t, _ in extract_mentions("https://myblog.example.net/post", content, media)
    }
    assert found == {
        (KIND_DOMAIN, "myblog.example.net"),
        (KIND_DOMAIN, "other.example.org"),
        (KIND_YOUTUBE_VIDEO, "dQw4w9WgXcQ"),
        (KIND_SUBREDDIT, "r/homelab"),
    }


def test_own_url_on_the_source_is_not_a_mention():
    # a reddit post names its own subreddit: that's the source, not news
    assert extract_mentions("https://www.reddit.com/r/homelab/comments/x/y/", "", None) == []
    # a blog post on the blog's own feed is the source itself
    assert extract_mentions(
        "https://myblog.example.net/post", "", None, source_hosts={"myblog.example.net"}
    ) == []
    # a Hacker News link post points somewhere new
    assert [m[:2] for m in extract_mentions(
        "https://article.example.com/x", "", None, source_hosts={"news.ycombinator.com"}
    )] == [(KIND_DOMAIN, "article.example.com")]


def _store(content: str) -> ItemStrict:
    item = ItemStrict(
        url=f"https://site.example.com/{uuid.uuid4()}",
        title="t", domain="site.example.com", excerpt="", content=content,
    )
    item.create()
    return item


def _mentions(item) -> set:
    with get_db_con() as cur:
        cur.execute(
            "SELECT kind, target FROM item_mentions WHERE item_url_hash = %s",
            (item.url_hash,),
        )
        return {(r["kind"], r["target"]) for r in cur.fetchall()}


def test_job_reads_each_article_once_and_again_after_clear():
    item = _store('<a href="https://www.reddit.com/r/selfhosted">r/selfhosted</a>')
    assert extract_mentions_job() == 1
    assert (KIND_SUBREDDIT, "r/selfhosted") in _mentions(item)
    assert extract_mentions_job() == 0

    clear_mentions(item.url_hash)
    assert extract_mentions_job() == 1
