"""Candidate embedding models: the backfill that stores their vectors apart
from the live ones, and the methods that swap them in."""

import uuid
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
from pydantic import HttpUrl

from config import config
from db.base import get_db_con
from db.item import ItemLoose
from db.item_state import ItemState
from ranking.experiments import embeddings
from ranking.models import ItemFeatures

START = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.fixture
def candidates(monkeypatch):
    values = {
        "EXPERIMENT_TEXT_EMBEDDING_MODELS": "new-text:1b",
        "EXPERIMENT_IMAGE_EMBEDDING_MODELS": "org/new-picture",
    }
    original = config.get

    def get(key, *args, **kwargs):
        if key in values:
            return values[key]
        return original(key, *args, **kwargs)

    monkeypatch.setattr(config, "get", get)
    return values


def test_a_model_name_becomes_part_of_a_method_name():
    assert embeddings.slug("qwen3-embedding:0.6b") == "qwen3_embedding_0_6b"
    assert embeddings.slug("google/siglip2-base-patch16-224") == (
        "siglip2_base_patch16_224"
    )


def _feed(n=80, seed=0):
    """The live text vectors are noise. The candidate text model and the
    candidate picture model both see the taste."""
    rng = np.random.default_rng(seed)
    items = []
    for index in range(n):
        liked = index % 2 == 0
        signal = np.array([3.0 if liked else -3.0, 0.0, 0.0, 0.0]) + rng.normal(size=4)
        items.append(
            ItemFeatures(
                url_hash=f"item-{index}",
                embedding=rng.normal(size=4),
                image_embedding=rng.normal(size=4),
                has_image=True,
                source="one source",
                label=1.0 if liked else -1.0,
                label_date=START + timedelta(hours=index),
                context={
                    "vectors": {
                        "text:new-text:1b": signal,
                        "image:org/new-picture": signal[::-1].copy(),
                    }
                },
            )
        )
    return items


def _auc(model, train, test):
    model.fit(train)
    scores, _ = model.predict(test)
    labels = np.asarray([i.label for i in test])
    up, down = scores[labels > 0], scores[labels < 0]
    return float(np.mean(up[:, None] > down[None, :]))


def test_a_candidate_model_is_used_in_place_of_the_live_one(candidates):
    items = _feed()
    train, test = items[:60], items[60:]
    methods = {m.name: m for m in embeddings.embedding_models()}
    assert _auc(methods["blend_text_new_text_1b"], train, test) > 0.9
    assert _auc(methods["blend_image_new_picture"], train, test) > 0.9
    assert _auc(methods["picture_only_new_picture"], train, test) > 0.9
    # the live vectors are noise, and the methods that read only them say so
    assert _auc(methods["picture_only"], train, test) < 0.8
    # nothing was changed on the articles themselves
    assert all(i.embedding is not None and len(i.embedding) == 4 for i in items)


def test_a_picture_the_live_path_ignores_stays_ignored(candidates):
    """An article whose picture was taken down has no live image vector, and
    the candidate's stored copy must not bring it back."""
    item = _feed(n=1)[0]
    item.image_embedding = None
    model = embeddings.SwappedEmbeddingModel(
        embeddings.SVRModel, "blend_image_x", image="org/new-picture"
    )
    assert model._swap([item])[0].image_embedding is None


def test_a_candidate_is_left_out_until_it_covers_the_feed(candidates):
    items = _feed(n=10)
    for item in items[:3]:
        del item.context["vectors"]["text:new-text:1b"]
    covered = embeddings.coverage(items)
    assert covered == {"text:new-text:1b": 0.7, "image:org/new-picture": 1.0}
    names = {m.name for m in embeddings.embedding_models(covered)}
    assert "blend_text_new_text_1b" not in names
    assert "blend_image_new_picture" in names
    assert "blend_text_new_text_1b" in embeddings.expected_names()


def _voted_item(user, feed, index, picture=True):
    item = ItemLoose(
        url=HttpUrl(f"http://example.com/{uuid.uuid4()}/"),
        title=f"Article {index}",
        content="<p>words</p>",
        image_url="http://example.com/picture.jpg" if picture else None,
        embeddings={"live-text": [1.0, 0.0]},
        image_embeddings={"live-picture": [0.0, 1.0]} if picture else None,
    )
    item.create()
    feed.add_items(item)
    ItemState.set_state(
        user_hash=user.name_hash,
        feed_hash=feed.name_hash,
        item_url_hash=item.url_hash,
        score=1,
        is_read=True,
    )
    return item


def test_the_backfill_embeds_voted_articles_and_keeps_live_vectors_alone(
    existing_user, existing_feed, candidates, monkeypatch
):
    with_picture = _voted_item(existing_user, existing_feed, 0)
    without_picture = _voted_item(existing_user, existing_feed, 1, picture=False)
    unvoted = ItemLoose(url=HttpUrl(f"http://example.com/{uuid.uuid4()}/"))
    unvoted.create()

    texts, pictures = [], []

    def fake_text(prompt, model, num_ctx, label=""):
        texts.append(model)
        return [0.5, 0.5, 0.5]

    def fake_image(url, model=None):
        pictures.append(model)
        if len(pictures) == 1:
            raise embeddings.ImageEmbedError("host said no")
        return [0.25] * 5

    monkeypatch.setattr(embeddings, "embed_text", fake_text)
    monkeypatch.setattr(embeddings, "embed_image", fake_image)
    monkeypatch.setattr(embeddings, "_ensure_pulled", lambda model: None)
    monkeypatch.setattr(embeddings, "_prepare_image_model", lambda model: None)
    monkeypatch.setattr(config, "get", _with_hosts(config.get))

    embeddings.backfill_experiment_embeddings_job()

    # both voted articles have words; only one has a picture, which failed
    assert texts == ["new-text:1b", "new-text:1b"]
    assert pictures == ["org/new-picture"]
    stored = embeddings.load_vectors(
        [with_picture.url_hash, without_picture.url_hash, unvoted.url_hash]
    )
    assert set(stored) == {with_picture.url_hash, without_picture.url_hash}
    assert list(stored[with_picture.url_hash]) == ["text:new-text:1b"]
    with get_db_con() as cur:
        cur.execute(
            "SELECT attempts, error FROM experiment_embeddings WHERE kind = 'image'"
        )
        failed = cur.fetchone()
    assert failed["attempts"] == 1 and "host said no" in failed["error"]

    # a failure waits before it is tried again, so a second pass does nothing
    embeddings.backfill_experiment_embeddings_job()
    assert len(pictures) == 1 and len(texts) == 2

    live = ItemLoose.read(with_picture.url_hash)
    assert live.embeddings == {"live-text": [1.0, 0.0]}
    assert live.image_embeddings == {"live-picture": [0.0, 1.0]}


def _with_hosts(get):
    def wrapped(key, *args, **kwargs):
        if key in ("OLLAMA_HOST", "IMAGE_EMBED_HOST"):
            return "somewhere"
        return get(key, *args, **kwargs)

    return wrapped


def test_a_picture_model_that_cannot_load_fails_no_pictures(
    existing_user, existing_feed, candidates, monkeypatch
):
    """A model the service cannot load says nothing about the pictures, so
    none of them is held back for it, and the task says why."""
    item = _voted_item(existing_user, existing_feed, 0)
    summaries = []

    def not_ready(model):
        raise embeddings.ModelNotReady("could not load: model not offered")

    def no_picture_calls(url, model=None):
        raise AssertionError("no picture should be sent to a model not ready")

    monkeypatch.setattr(embeddings, "embed_text", lambda *a, **k: [0.5, 0.5])
    monkeypatch.setattr(embeddings, "embed_image", no_picture_calls)
    monkeypatch.setattr(embeddings, "_ensure_pulled", lambda model: None)
    monkeypatch.setattr(embeddings, "_prepare_image_model", not_ready)
    monkeypatch.setattr(
        embeddings,
        "finish_run",
        lambda run_id, status, detail: summaries.append(detail),
    )
    monkeypatch.setattr(config, "get", _with_hosts(config.get))

    embeddings.backfill_experiment_embeddings_job()

    with get_db_con() as cur:
        cur.execute(
            "SELECT 1 FROM experiment_embeddings "
            "WHERE item_url_hash = %s AND kind = 'image'",
            (item.url_hash,),
        )
        assert cur.fetchone() is None
    assert (
        "org/new-picture: not ready, could not load: model not offered"
        in (summaries[-1])
    )


def test_failures_are_counted_by_cause_not_by_picture():
    one = embeddings._reason(
        "ImageEmbedError: could not fetch image: https://a.example/1.jpg (403)"
    )
    two = embeddings._reason(
        "ImageEmbedError: could not fetch image: https://b.example/2.jpg (403)"
    )
    assert one == two
