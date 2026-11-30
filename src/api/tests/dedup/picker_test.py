"""Mark as duplicate: the candidates offered, the merge, and Undo."""

import math

from dedup import fingerprint_job
from dedup.labels import label_count
from neighbors.graph import neighbor_graph_job
from tests.dedup.detect_test import (
    _add_item,
    _embed,
    _group_of,
    _second_account,
)
from tests.dedup.image_test import _encode, _photo, _with_picture, pictures  # noqa: F401
from tests.testing_utils import build_api_request_args


def _candidates(client, token, item, limit=8):
    args = build_api_request_args(
        path="/item/duplicate_candidates",
        params={"item_url_hash": item.url_hash, "limit": limit},
        token=token,
    )
    response = client.get(**args)
    assert response.status_code == 200, response.text
    return response.json()["candidates"]


def _merge(client, token, item, *others):
    args = build_api_request_args(
        path="/item/mark_duplicate",
        data={
            "item_url_hash": item.url_hash,
            "other_hashes": [o.url_hash for o in others],
        },
        token=token,
    )
    return client.post(**args)


def _undo(client, token, undo):
    args = build_api_request_args(path="/item/undo_duplicate", data=undo, token=token)
    return client.post(**args)


# ---------- the candidates ----------


def test_the_same_picture_tops_the_list(client, token, existing_feed, pictures):
    original = _photo(61)
    pictures["https://i.example.com/a.jpg"] = _encode(original)
    pictures["https://i.example.com/b.jpg"] = _encode(original.resize((600, 450)), quality=50)
    pictures["https://i.example.com/c.jpg"] = _encode(_photo(62))
    a = _with_picture(existing_feed, "https://www.reddit.com/r/a/1/", "https://i.example.com/a.jpg", title="My cat")
    b = _with_picture(existing_feed, "https://www.reddit.com/r/b/2/", "https://i.example.com/b.jpg", title="Look at him go")
    _with_picture(existing_feed, "https://www.reddit.com/r/c/3/", "https://i.example.com/c.jpg", title="Unrelated")
    fingerprint_job.fingerprint_images_job()

    found = _candidates(client, token, a)

    assert found[0]["item_hash"] == b.url_hash
    assert found[0]["reasons"][0]["kind"] == "same_picture"
    assert found[0]["item_thumbnail_url"] == "https://i.example.com/b.jpg"
    assert len(found) == 1


def test_a_similar_title_is_offered_with_its_reason(client, token, existing_feed):
    a = _add_item(existing_feed, "https://a.example.com/1", title="Fed holds interest rates steady in December")
    b = _add_item(existing_feed, "https://b.example.com/2", title="Fed holds rates steady in December meeting")
    _add_item(existing_feed, "https://c.example.com/3", title="Local team wins the cup")

    found = _candidates(client, token, a)

    assert [c["item_hash"] for c in found] == [b.url_hash]
    assert found[0]["reasons"][0]["kind"] == "similar_title"


def test_similar_text_is_offered(client, token, existing_feed):
    a = _embed(_add_item(existing_feed, "https://a.example.com/1", title="One"), 0.0)
    b = _embed(_add_item(existing_feed, "https://b.example.com/2", title="Two"), 0.5)
    neighbor_graph_job()

    found = _candidates(client, token, a)

    assert found[0]["item_hash"] == b.url_hash
    assert found[0]["reasons"][0]["kind"] == "similar_text"
    assert math.isclose(found[0]["reasons"][0]["value"], math.cos(0.5), abs_tol=0.01)


def test_articles_already_merged_are_left_out(client, token, existing_user, existing_feed):
    a = _add_item(existing_feed, "https://example.com/story?utm_source=a", title="Same story")
    _add_item(existing_feed, "https://example.com/story?utm_source=b", title="Same story")
    neighbor_graph_job()
    assert _group_of(existing_user, a.url_hash)

    assert _candidates(client, token, a) == []


def test_candidates_come_from_other_feeds_too(client, token, existing_user, existing_feed):
    """The copy you remember may be in another of your feeds."""
    from db.feed import Feed

    other = Feed(user_hash=existing_user.name_hash, name="Elsewhere")
    other.create()
    a = _add_item(existing_feed, "https://a.example.com/1", title="Volcano erupts in Iceland overnight")
    b = _add_item(other, "https://b.example.com/2", title="Volcano erupts overnight in Iceland")

    found = _candidates(client, token, a)

    assert found[0]["item_hash"] == b.url_hash
    assert found[0]["item_feed_name"] == "Elsewhere"


def test_another_account_s_articles_are_never_offered(client, token, existing_feed):
    a = _add_item(existing_feed, "https://a.example.com/1", title="Volcano erupts in Iceland overnight")
    _, their_feed = _second_account("picker-stranger")
    _add_item(their_feed, "https://b.example.com/2", title="Volcano erupts in Iceland overnight")

    assert _candidates(client, token, a) == []


def test_an_article_you_do_not_hold_is_404(client, token, existing_feed):
    _, their_feed = _second_account("picker-stranger-2")
    theirs = _add_item(their_feed, "https://b.example.com/2")
    args = build_api_request_args(
        path="/item/duplicate_candidates",
        params={"item_url_hash": theirs.url_hash},
        token=token,
    )
    assert client.get(**args).status_code == 404


# ---------- the merge ----------


def test_marking_two_articles_merges_them(client, token, existing_user, existing_feed):
    a = _add_item(existing_feed, "https://a.example.com/1")
    b = _add_item(existing_feed, "https://b.example.com/2")

    body = _merge(client, token, a, b).json()

    assert body["outcome"] == "merged"
    group_a = _group_of(existing_user, a.url_hash)
    assert group_a["group_hash"] == _group_of(existing_user, b.url_hash)["group_hash"]
    assert group_a["signal"] == "confirmed"
    # your pick is a training label for the duplicate model
    assert label_count(existing_user.name_hash) == (1, 0)


def test_marking_joins_the_group_of_any_member_you_pick(
    client, token, existing_user, existing_feed
):
    """The review queue only joins a group through its representative. Here you
    named the article yourself, so whichever member you picked is enough."""
    first = _add_item(existing_feed, "https://example.com/story?utm_source=a")
    second = _add_item(existing_feed, "https://example.com/story?utm_source=b")
    neighbor_graph_job()
    group = _group_of(existing_user, first.url_hash)["group_hash"]
    member = second if group == first.url_hash else first
    newcomer = _add_item(existing_feed, "https://elsewhere.example.com/x")

    _merge(client, token, newcomer, member)

    assert _group_of(existing_user, newcomer.url_hash)["group_hash"] == group


def test_marking_two_grouped_articles_folds_the_smaller_group_in(
    client, token, existing_user, existing_feed
):
    big = [
        _add_item(existing_feed, f"https://example.com/big?utm_source={i}")
        for i in range(3)
    ]
    small = [
        _add_item(existing_feed, f"https://example.com/small?utm_source={i}")
        for i in range(2)
    ]
    neighbor_graph_job()
    big_group = _group_of(existing_user, big[0].url_hash)["group_hash"]

    _merge(client, token, small[0], big[1])

    for item in big + small:
        assert _group_of(existing_user, item.url_hash)["group_hash"] == big_group
    # members that were not named keep the signal that grouped them
    unnamed = _group_of(existing_user, small[1].url_hash)
    assert unnamed["signal"] == "canonical_url"


def test_marking_an_article_as_its_own_duplicate_is_refused(client, token, existing_feed):
    a = _add_item(existing_feed, "https://a.example.com/1")
    assert _merge(client, token, a, a).status_code == 422


def test_marking_another_account_s_article_is_refused(client, token, existing_feed):
    a = _add_item(existing_feed, "https://a.example.com/1")
    _, their_feed = _second_account("picker-stranger-3")
    theirs = _add_item(their_feed, "https://b.example.com/2")
    assert _merge(client, token, a, theirs).status_code == 404


# ---------- undo ----------


def test_undo_puts_two_single_articles_back(client, token, existing_user, existing_feed):
    a = _add_item(existing_feed, "https://a.example.com/1")
    b = _add_item(existing_feed, "https://b.example.com/2")
    undo = _merge(client, token, a, b).json()["undo"]

    response = _undo(client, token, undo)

    assert response.status_code == 200, response.text
    assert _group_of(existing_user, a.url_hash) is None
    assert _group_of(existing_user, b.url_hash) is None
    # and no training label is left behind
    assert label_count(existing_user.name_hash) == (0, 0)


def test_undo_unfolds_a_folded_group(client, token, existing_user, existing_feed):
    big = [
        _add_item(existing_feed, f"https://example.com/big?utm_source={i}")
        for i in range(3)
    ]
    small = [
        _add_item(existing_feed, f"https://example.com/small?utm_source={i}")
        for i in range(2)
    ]
    neighbor_graph_job()
    big_group = _group_of(existing_user, big[0].url_hash)["group_hash"]
    small_group = _group_of(existing_user, small[0].url_hash)["group_hash"]

    undo = _merge(client, token, small[0], big[1]).json()["undo"]
    _undo(client, token, undo)

    assert all(_group_of(existing_user, i.url_hash)["group_hash"] == big_group for i in big)
    for item in small:
        row = _group_of(existing_user, item.url_hash)
        assert row["group_hash"] == small_group
        assert row["signal"] == "canonical_url"


def test_undo_restores_an_earlier_verdict(client, token, existing_user, existing_feed):
    """If you had said "not a duplicate" before, Undo brings that back rather
    than erasing it."""
    from dedup.labels import record_label

    a = _add_item(existing_feed, "https://a.example.com/1")
    b = _add_item(existing_feed, "https://b.example.com/2")
    record_label(existing_user.name_hash, a.url_hash, b.url_hash, False)

    undo = _merge(client, token, a, b).json()["undo"]
    assert label_count(existing_user.name_hash) == (1, 0)
    _undo(client, token, undo)

    assert label_count(existing_user.name_hash) == (0, 1)


def test_any_time_reaches_past_the_window(client, token, existing_feed):
    """The picker looks a month either way by default; the toggle lifts that
    for a copy seen longer ago."""
    from datetime import datetime, timedelta, timezone

    from config import config

    now = datetime.now(timezone.utc)
    a = _add_item(existing_feed, "https://a.example.com/1", title="Volcano erupts in Iceland overnight", published=now)
    old = _add_item(
        existing_feed,
        "https://b.example.com/2",
        title="Volcano erupts in Iceland overnight",
        published=now - timedelta(days=config.get_int("DUPLICATE_PICKER_DAYS") + 10),
    )

    assert _candidates(client, token, a) == []

    args = build_api_request_args(
        path="/item/duplicate_candidates",
        params={"item_url_hash": a.url_hash, "any_time": True},
        token=token,
    )
    body = client.get(**args).json()
    assert body["window_days"] is None
    assert [c["item_hash"] for c in body["candidates"]] == [old.url_hash]


# ---------- several picks at once ----------


def test_several_picks_become_one_group(client, token, existing_user, existing_feed):
    a = _add_item(existing_feed, "https://a.example.com/1")
    b = _add_item(existing_feed, "https://b.example.com/2")
    c = _add_item(existing_feed, "https://c.example.com/3")

    body = _merge(client, token, a, b, c).json()

    assert body["outcome"] == "merged"
    assert body["merged"] == 2
    groups = {_group_of(existing_user, i.url_hash)["group_hash"] for i in (a, b, c)}
    assert len(groups) == 1
    assert label_count(existing_user.name_hash) == (2, 0)


def test_several_picks_across_groups_all_fold_together(
    client, token, existing_user, existing_feed
):
    one = [
        _add_item(existing_feed, f"https://example.com/one?utm_source={i}")
        for i in range(2)
    ]
    two = [
        _add_item(existing_feed, f"https://example.com/two?utm_source={i}")
        for i in range(2)
    ]
    neighbor_graph_job()
    loose = _add_item(existing_feed, "https://loose.example.com/x")

    _merge(client, token, loose, one[0], two[1])

    groups = {_group_of(existing_user, i.url_hash)["group_hash"] for i in one + two + [loose]}
    assert len(groups) == 1


def test_one_undo_reverses_every_pick(client, token, existing_user, existing_feed):
    one = [
        _add_item(existing_feed, f"https://example.com/one?utm_source={i}")
        for i in range(2)
    ]
    neighbor_graph_job()
    before = _group_of(existing_user, one[0].url_hash)["group_hash"]
    a = _add_item(existing_feed, "https://a.example.com/1")
    b = _add_item(existing_feed, "https://b.example.com/2")

    undo = _merge(client, token, a, b, one[1]).json()["undo"]
    assert len(undo["steps"]) == 2
    response = _undo(client, token, undo)

    assert response.status_code == 200, response.text
    assert _group_of(existing_user, a.url_hash) is None
    assert _group_of(existing_user, b.url_hash) is None
    assert all(_group_of(existing_user, i.url_hash)["group_hash"] == before for i in one)
    assert label_count(existing_user.name_hash) == (0, 0)


def test_picking_nothing_is_refused(client, token, existing_feed):
    a = _add_item(existing_feed, "https://a.example.com/1")
    assert _merge(client, token, a).status_code == 422
