"""The same picture posted twice: fingerprinting it, and grouping on it.

The case this exists for is one image posted to two subreddits. The two posts
have different URLs and different titles, and the host re-encodes each upload,
so the files differ too. The only thing the two articles share is how the
picture looks.
"""

import base64
import io
import random
from datetime import datetime, timedelta, timezone

import pytest
from PIL import Image, ImageDraw, ImageFilter

from config import config
from db.base import get_db_con
from dedup import fingerprint_job
from dedup.fingerprint import distance, fingerprint_bytes
from dedup.labels import record_label
from neighbors.graph import neighbor_graph_job
from tests.dedup.detect_test import _add_item, _group_of, _second_account


def _photo(seed: int, size=(800, 600)) -> Image.Image:
    """A picture with real structure: random shapes on a gradient. Two seeds
    give two pictures that look nothing alike."""
    rng = random.Random(seed)
    image = Image.new("RGB", size)
    draw = ImageDraw.Draw(image)
    for y in range(size[1]):
        shade = int(255 * y / size[1])
        draw.line([(0, y), (size[0], y)], fill=(shade, rng.randint(0, 80), 255 - shade))
    for _ in range(12):
        x0, y0 = rng.randint(0, size[0]), rng.randint(0, size[1])
        x1, y1 = x0 + rng.randint(40, 300), y0 + rng.randint(40, 300)
        draw.ellipse(
            [x0, y0, x1, y1],
            fill=(rng.randint(0, 255), rng.randint(0, 255), rng.randint(0, 255)),
        )
    return image


def _encode(image: Image.Image, fmt="JPEG", **kwargs) -> bytes:
    out = io.BytesIO()
    image.save(out, fmt, **kwargs)
    return out.getvalue()


# ---------- the fingerprint ----------


def test_a_reencoded_resized_copy_lands_a_few_bits_away():
    """What a second upload to another subreddit does to a picture: a resize
    and a harsher JPEG. The fingerprint has to shrug that off."""
    original = _photo(1)
    reposted = original.resize((640, 480)).filter(ImageFilter.GaussianBlur(0.6))

    a = fingerprint_bytes(_encode(original, quality=95))
    b = fingerprint_bytes(_encode(reposted, quality=40))

    assert distance(a.hash, b.hash) <= config.get_int("DUPLICATE_IMAGE_MAX_DISTANCE")
    assert (a.width, a.height) == (800, 600)
    assert (b.width, b.height) == (640, 480)


def test_a_png_and_a_jpeg_of_one_picture_match():
    original = _photo(2)
    a = fingerprint_bytes(_encode(original, "PNG"))
    b = fingerprint_bytes(_encode(original, quality=70))
    assert distance(a.hash, b.hash) <= config.get_int("DUPLICATE_IMAGE_MAX_DISTANCE")


def test_different_pictures_are_far_apart():
    hashes = [fingerprint_bytes(_encode(_photo(seed))).hash for seed in range(10)]
    closest = min(
        distance(hashes[i], hashes[j])
        for i in range(len(hashes))
        for j in range(i + 1, len(hashes))
    )
    assert closest > 2 * config.get_int("DUPLICATE_IMAGE_MAX_DISTANCE")


def test_a_blank_picture_has_no_fingerprint():
    """A flat image hashes to noise around zero and would match every other
    flat image, so it gets none."""
    assert fingerprint_bytes(_encode(Image.new("RGB", (800, 600), "white"))) is None


def test_bytes_that_are_not_a_picture_have_no_fingerprint():
    assert fingerprint_bytes(b"<html>Too many requests</html>") is None


def test_the_hash_fits_a_bigint():
    for seed in range(20):
        value = fingerprint_bytes(_encode(_photo(seed))).hash
        assert -(1 << 63) <= value < (1 << 63)


# ---------- the fingerprint pass ----------


@pytest.fixture
def pictures(monkeypatch):
    """Serve pictures by URL to the fingerprint pass instead of the network."""
    served = {}

    def fetch(url):
        if url not in served:
            from db.item import ImageEmbedError

            raise ImageEmbedError("could not fetch image: (HTTP 404)", [404])
        return base64.b64encode(served[url]).decode()

    monkeypatch.setattr(fingerprint_job, "fetch_image_base64", fetch)
    return served


def _with_picture(feed, url, picture_url, title="Title", published=None):
    item = _add_item(feed, url, title=title, published=published)
    with get_db_con() as cur:
        cur.execute(
            "UPDATE items SET image_url = %s WHERE url_hash = %s",
            (picture_url, item.url_hash),
        )
    return item


def _fingerprint_of(item):
    with get_db_con() as cur:
        cur.execute(
            "SELECT image_hash, image_width, image_height, image_hash_at, "
            "image_hash_attempts FROM items WHERE url_hash = %s",
            (item.url_hash,),
        )
        return cur.fetchone()


def test_the_pass_fingerprints_recent_pictures(existing_feed, pictures):
    item = _with_picture(existing_feed, "https://a.example.com/1", "https://i.example.com/1.jpg")
    pictures["https://i.example.com/1.jpg"] = _encode(_photo(3))

    fingerprint_job.fingerprint_images_job()

    row = _fingerprint_of(item)
    assert row["image_hash"] is not None
    assert (row["image_width"], row["image_height"]) == (800, 600)
    assert row["image_hash_at"] is not None


def test_an_unfetchable_picture_is_retried_then_left_alone(
    existing_feed, pictures, monkeypatch
):
    item = _with_picture(existing_feed, "https://a.example.com/1", "https://i.example.com/gone.jpg")
    attempts = config.get_int("IMAGE_FINGERPRINT_MAX_ATTEMPTS")

    for _ in range(attempts - 1):
        fingerprint_job.fingerprint_images_job()
        assert _fingerprint_of(item)["image_hash_at"] is None
    fingerprint_job.fingerprint_images_job()

    row = _fingerprint_of(item)
    assert row["image_hash"] is None
    assert row["image_hash_at"] is not None
    assert fingerprint_job.fingerprint_candidates(10) == []


def test_old_articles_are_not_fingerprinted(existing_feed, pictures):
    item = _with_picture(existing_feed, "https://a.example.com/1", "https://i.example.com/1.jpg")
    pictures["https://i.example.com/1.jpg"] = _encode(_photo(3))
    with get_db_con() as cur:
        cur.execute(
            "UPDATE items SET created_at = NOW() - make_interval(days => %s) "
            "WHERE url_hash = %s",
            (config.get_int("IMAGE_FINGERPRINT_DAYS") + 1, item.url_hash),
        )

    fingerprint_job.fingerprint_images_job()

    assert _fingerprint_of(item)["image_hash_at"] is None


def test_a_rescrape_that_changes_the_picture_clears_the_fingerprint(
    existing_feed, pictures
):
    item = _with_picture(existing_feed, "https://a.example.com/1", "https://i.example.com/1.jpg")
    pictures["https://i.example.com/1.jpg"] = _encode(_photo(3))
    fingerprint_job.fingerprint_images_job()

    fingerprint_job.clear_fingerprint(item.url_hash)

    row = _fingerprint_of(item)
    assert row["image_hash"] is None and row["image_hash_at"] is None
    assert [r["url_hash"] for r in fingerprint_job.fingerprint_candidates(10)] == [
        item.url_hash
    ]


# ---------- grouping on the picture ----------


def _repost(feed, pictures, n, seed=7, **kwargs):
    """``n`` posts of one picture on different subreddits: different URLs,
    different titles, and each upload re-encoded differently."""
    original = _photo(seed)
    items = []
    for i in range(n):
        picture_url = f"https://i.example.com/{seed}-{i}.jpg"
        copy = original.resize((800 - 40 * i, 600 - 30 * i))
        pictures[picture_url] = _encode(copy, quality=90 - 10 * i)
        items.append(
            _with_picture(
                feed,
                f"https://www.reddit.com/r/sub{i}/comments/{seed}{i}/post/",
                picture_url,
                title=f"A completely different title {i}",
                **kwargs,
            )
        )
    return items


def test_the_same_picture_on_two_subreddits_is_one_article(
    existing_user, existing_feed, pictures
):
    """The case this was built for."""
    a, b = _repost(existing_feed, pictures, 2)

    fingerprint_job.fingerprint_images_job()
    neighbor_graph_job()

    group_a = _group_of(existing_user, a.url_hash)
    group_b = _group_of(existing_user, b.url_hash)
    assert group_a and group_b
    assert group_a["group_hash"] == group_b["group_hash"]
    assert group_a["signal"] == "image_hash"
    assert 0.9 <= group_a["confidence"] <= 1.0


def test_a_repost_found_unique_before_its_fingerprint_is_regrouped(
    existing_user, existing_feed, pictures
):
    """The similarity pass usually reaches an article before its picture has
    been fingerprinted. Fingerprinting it has to bring it back for another
    look, rather than leaving it unique until the re-sweep days later."""
    a, b = _repost(existing_feed, pictures, 2)
    neighbor_graph_job()
    assert _group_of(existing_user, a.url_hash) is None

    fingerprint_job.fingerprint_images_job()
    neighbor_graph_job()

    assert _group_of(existing_user, a.url_hash)["group_hash"] == _group_of(
        existing_user, b.url_hash
    )["group_hash"]


def test_three_reposts_are_one_group(existing_user, existing_feed, pictures):
    items = _repost(existing_feed, pictures, 3)
    fingerprint_job.fingerprint_images_job()
    neighbor_graph_job()
    groups = {_group_of(existing_user, i.url_hash)["group_hash"] for i in items}
    assert len(groups) == 1


def test_different_pictures_are_not_grouped(existing_user, existing_feed, pictures):
    a = _repost(existing_feed, pictures, 1, seed=11)[0]
    b = _repost(existing_feed, pictures, 1, seed=12)[0]
    fingerprint_job.fingerprint_images_job()
    neighbor_graph_job()
    assert _group_of(existing_user, a.url_hash) is None
    assert _group_of(existing_user, b.url_hash) is None


def test_a_site_banner_on_every_article_is_not_a_duplicate(
    existing_user, existing_feed, pictures
):
    """A site that puts its own banner on every article gives them all the
    same large picture. That is a logo, not a repost, and must not collapse
    the site's articles into one."""
    banner = _encode(_photo(21, size=(1200, 630)))
    pictures["https://news.example.com/banner.jpg"] = banner
    items = [
        _with_picture(
            existing_feed,
            f"https://news.example.com/story-{i}",
            "https://news.example.com/banner.jpg",
            title=f"Story number {i}",
        )
        for i in range(config.get_int("DUPLICATE_IMAGE_MAX_SHARED") + 2)
    ]

    fingerprint_job.fingerprint_images_job()
    neighbor_graph_job()

    assert all(_group_of(existing_user, i.url_hash) is None for i in items)


def test_an_icon_sized_picture_is_not_a_duplicate(
    existing_user, existing_feed, pictures
):
    """A favicon or avatar is too small to be a post."""
    icon = _photo(31, size=(64, 64))
    pictures["https://i.example.com/icon-a.png"] = _encode(icon, "PNG")
    pictures["https://i.example.com/icon-b.png"] = _encode(icon, "PNG")
    a = _with_picture(existing_feed, "https://a.example.com/x", "https://i.example.com/icon-a.png")
    b = _with_picture(existing_feed, "https://b.example.com/y", "https://i.example.com/icon-b.png")

    fingerprint_job.fingerprint_images_job()
    neighbor_graph_job()

    assert _group_of(existing_user, a.url_hash) is None
    assert _group_of(existing_user, b.url_hash) is None


def test_a_pair_you_rejected_is_not_grouped_on_its_picture(
    existing_user, existing_feed, pictures
):
    a, b = _repost(existing_feed, pictures, 2)
    record_label(existing_user.name_hash, a.url_hash, b.url_hash, False)

    fingerprint_job.fingerprint_images_job()
    neighbor_graph_job()

    assert _group_of(existing_user, a.url_hash) is None


def test_the_window_applies_to_the_picture_too(
    existing_user, existing_feed, pictures
):
    """The same picture posted again months later is a new post."""
    now = datetime.now(timezone.utc)
    original = _photo(41)
    pictures["https://i.example.com/old.jpg"] = _encode(original)
    pictures["https://i.example.com/new.jpg"] = _encode(original, quality=60)
    old = _with_picture(
        existing_feed,
        "https://www.reddit.com/r/a/comments/1/",
        "https://i.example.com/old.jpg",
        published=now - timedelta(days=config.get_int("DUPLICATE_WINDOW_DAYS") + 5),
    )
    new = _with_picture(
        existing_feed,
        "https://www.reddit.com/r/b/comments/2/",
        "https://i.example.com/new.jpg",
        published=now,
    )

    fingerprint_job.fingerprint_images_job()
    neighbor_graph_job()

    assert _group_of(existing_user, old.url_hash) is None
    assert _group_of(existing_user, new.url_hash) is None


def test_the_picture_signal_never_crosses_accounts(
    existing_user, existing_feed, pictures
):
    _, other_feed = _second_account("picture-stranger")
    original = _photo(51)
    pictures["https://i.example.com/mine.jpg"] = _encode(original)
    pictures["https://i.example.com/theirs.jpg"] = _encode(original, quality=60)
    mine = _with_picture(existing_feed, "https://www.reddit.com/r/a/comments/1/", "https://i.example.com/mine.jpg")
    _with_picture(other_feed, "https://www.reddit.com/r/b/comments/2/", "https://i.example.com/theirs.jpg")

    fingerprint_job.fingerprint_images_job()
    neighbor_graph_job()

    assert _group_of(existing_user, mine.url_hash) is None
