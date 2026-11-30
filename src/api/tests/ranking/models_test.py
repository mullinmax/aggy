"""Pure-python tests for the vote-prediction models (no database)."""

from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from ranking.models import (
    LIVE_MODEL_LADDER,
    GlobalMeanModel,
    ItemFeatures,
    KNNEmbeddingModel,
    RandomForestModel,
    RandomModel,
    SVRModel,
    SVRPriorBlendModel,
    SourcePriorKNNModel,
    _SklearnModel,
    all_models,
    evaluate_models,
    live_model_name,
)
from sklearn.linear_model import Ridge


class LinearProbe(_SklearnModel):
    """A plain linear model on the shared design matrix. The live zoo no
    longer has one, but a linear fit is still the clearest way to check that a
    feature reaches the matrix the models learn from."""

    name = "linear_probe"
    min_labels = 5

    def _build_estimator(self):
        return Ridge(alpha=10.0)


def make_item(idx, embedding, label=None, source="src", author="alice"):
    return ItemFeatures(
        url_hash=f"item{idx}",
        embedding=np.asarray(embedding, dtype=float),
        source=source,
        author=author,
        date_published=datetime.now(timezone.utc) - timedelta(days=idx),
        has_image=idx % 2 == 0,
        label=label,
    )


def two_cluster_data(n=30, dim=8, seed=0):
    """Upvoted items cluster around +e0, downvoted around -e0."""
    rng = np.random.default_rng(seed)
    items = []
    for i in range(n):
        label = 1.0 if i % 2 == 0 else -1.0
        center = np.zeros(dim)
        center[0] = label * 5
        emb = center + rng.normal(0, 0.5, dim)
        items.append(
            make_item(i, emb, label=label, source="up" if label > 0 else "down")
        )
    return items


def test_global_mean_predicts_mean():
    items = [
        make_item(i, [1, 0], label=lab) for i, lab in enumerate([1.0, 1.0, -1.0, 1.0])
    ]
    model = GlobalMeanModel()
    model.fit(items)
    scores, confs = model.predict(items)
    assert scores == pytest.approx(np.full(4, 0.5))
    assert (confs >= 0).all() and (confs <= 1).all()


def test_knn_predicts_nearest_vote():
    items = two_cluster_data()
    model = KNNEmbeddingModel()
    model.fit(items)
    up_probe = make_item(100, [5, 0, 0, 0, 0, 0, 0, 0])
    down_probe = make_item(101, [-5, 0, 0, 0, 0, 0, 0, 0])
    scores, confs = model.predict([up_probe, down_probe])
    assert scores[0] > 0.5
    assert scores[1] < -0.5
    assert (confs > 0).all()


def test_knn_without_embedding_falls_back():
    items = two_cluster_data(n=10)
    model = KNNEmbeddingModel()
    model.fit(items)
    probe = ItemFeatures(url_hash="noemb")
    scores, confs = model.predict([probe])
    assert -1 <= scores[0] <= 1
    assert confs[0] <= 0.1


def test_image_embedding_is_a_distinct_feature():
    """With identical text, the image embedding alone must move the score, so
    the picture is genuinely weighed apart from the words and the has-image
    flag."""
    items = []
    for i in range(40):
        liked = i % 2 == 0
        items.append(
            ItemFeatures(
                url_hash=f"img{i}",
                embedding=np.array([0.3, 0.3]),  # constant text for everyone
                image_embedding=np.array([1.0, 0.0] if liked else [-1.0, 0.0]),
                has_image=True,
                label=1.0 if liked else -1.0,
            )
        )
    model = LinearProbe()
    model.fit(items)
    same_text = np.array([0.3, 0.3])
    liked = ItemFeatures(
        url_hash="cl",
        embedding=same_text,
        image_embedding=np.array([1.0, 0.0]),
        has_image=True,
    )
    disliked = ItemFeatures(
        url_hash="cd",
        embedding=same_text,
        image_embedding=np.array([-1.0, 0.0]),
        has_image=True,
    )
    scores, _ = model.predict([liked, disliked])
    assert scores[0] > scores[1]


def test_missing_image_embedding_is_backward_compatible():
    """A feed with no image embeddings still trains and predicts (the image
    block is simply zero-width)."""
    items = two_cluster_data(n=20)  # none carry an image embedding
    model = LinearProbe()
    model.fit(items)
    scores, _ = model.predict(_up_down_probes())
    assert scores[0] > 0 > scores[1]


def _up_down_probes():
    return [
        make_item(100, [5, 0, 0, 0, 0, 0, 0, 0]),
        make_item(101, [-5, 0, 0, 0, 0, 0, 0, 0]),
    ]


def test_svr_learns_direction():
    items = two_cluster_data(n=40)
    model = SVRModel()
    model.fit(items)
    scores, confs = model.predict(_up_down_probes())
    assert scores[0] > 0 > scores[1]
    assert (np.abs(scores) <= 1).all()
    assert (confs >= 0).all() and (confs <= 1).all()


def test_random_forest_learns_direction():
    items = two_cluster_data(n=40)
    model = RandomForestModel(n_trees=25)
    model.fit(items)
    scores, confs = model.predict(_up_down_probes())
    assert scores[0] > 0 > scores[1]
    assert (np.abs(scores) <= 1).all()
    assert (confs >= 0).all() and (confs <= 1).all()


def test_svr_prior_blend_learns_direction():
    items = two_cluster_data(n=40)
    model = SVRPriorBlendModel()
    model.fit(items)
    scores, confs = model.predict(_up_down_probes())
    assert scores[0] > 0 > scores[1]
    assert (np.abs(scores) <= 1).all()
    assert (confs >= 0).all() and (confs <= 1).all()


def test_svr_prior_blend_hears_the_source_when_the_text_says_nothing():
    """Identical text everywhere: only the source-and-author half of the blend
    has anything to go on, and it must still come through."""
    items = [
        make_item(
            i, [1, 0], label=1.0 if i % 2 else -1.0, source="good" if i % 2 else "bad"
        )
        for i in range(40)
    ]
    model = SVRPriorBlendModel()
    model.fit(items)
    scores, _ = model.predict(
        [make_item(100, [1, 0], source="good"), make_item(101, [1, 0], source="bad")]
    )
    assert scores[0] > scores[1]


def test_svr_prior_blend_scores_a_batch_the_same_as_one_article():
    """The live feed scores new articles a few at a time, so a score must not
    depend on what else is in the batch."""
    items = two_cluster_data(n=40)
    model = SVRPriorBlendModel()
    model.fit(items)
    probes = _up_down_probes()
    together, _ = model.predict(probes)
    alone = [model.predict([p])[0][0] for p in probes]
    assert together == pytest.approx(alone)


def test_live_ladder_uses_the_blend_once_there_are_votes_for_it():
    assert LIVE_MODEL_LADDER[0] == "svr_prior_blend"
    assert live_model_name(12) == "svr_prior_blend"
    assert live_model_name(8) == "source_prior_knn"
    assert live_model_name(3) == "knn_embedding"
    assert {m.name for m in all_models()} >= set(LIVE_MODEL_LADDER)
    assert SourcePriorKNNModel.min_labels < SVRPriorBlendModel.min_labels


def test_random_model_predicts_in_range_and_reproducibly():
    items = two_cluster_data(n=20)
    model = RandomModel()
    model.fit(items)
    probes = _up_down_probes()
    scores, confs = model.predict(probes)
    assert (np.abs(scores) <= 1).all()
    assert (confs >= 0).all() and (confs <= 1).all()
    # same seed -> same guesses, so the stats don't jitter on every recompute
    again = RandomModel()
    again.fit(items)
    assert again.predict(probes)[0] == pytest.approx(scores)


def test_random_baseline_is_never_chosen():
    # separable data: real models beat chance, and the random baseline — even
    # if it got lucky — is excluded from winning because it's not rankable
    items = two_cluster_data(n=40)
    stats = evaluate_models(items)
    by_name = {s.model_name: s for s in stats}
    assert by_name["random"].mae is not None  # still reported for comparison
    assert not by_name["random"].chosen
    assert next(m for m in all_models() if m.name == "random").rankable is False


def test_evaluate_models_reports_all_and_picks_one():
    items = two_cluster_data(n=30)
    stats = evaluate_models(items)
    names = {s.model_name for s in stats}
    assert names == {m.name for m in all_models()}
    chosen = [s for s in stats if s.chosen]
    assert len(chosen) == 1
    # separable data: the winner must clearly beat the do-nothing baseline
    baseline = next(s for s in stats if s.model_name == "global_mean")
    assert chosen[0].mae < baseline.mae
    # knn should do very well on clustered embeddings
    knn = next(s for s in stats if s.model_name == "knn_embedding")
    assert knn.mae < 0.5
    assert knn.sign_accuracy > 0.8


def test_evaluate_all_models_when_well_labeled():
    # with plenty of votes every model (including the forest) should be
    # eligible, produce real metrics, and one winner is chosen
    items = two_cluster_data(n=60)
    stats = evaluate_models(items)
    by_name = {s.model_name: s for s in stats}
    assert set(by_name) == {m.name for m in all_models()}
    for name in ("svr", "svr_prior_blend", "random_forest", "source_prior_knn"):
        assert by_name[name].mae is not None, f"{name} produced no metrics"
    chosen = [s for s in stats if s.chosen]
    assert len(chosen) == 1
    baseline = by_name["global_mean"]
    assert chosen[0].mae <= baseline.mae


def test_evaluate_models_with_few_labels():
    # 3 labels: heavy models are skipped (null metrics) but eval still works
    items = two_cluster_data(n=3)
    stats = evaluate_models(items)
    by_name = {s.model_name: s for s in stats}
    assert by_name["svr"].mae is None
    assert by_name["random_forest"].mae is None
    assert by_name["knn_embedding"].mae is not None
    assert any(s.chosen for s in stats)


def test_evaluate_models_no_labels():
    stats = evaluate_models([])
    assert all(s.mae is None for s in stats)
    assert not any(s.chosen for s in stats)


def test_age_days_uses_vote_date_for_labeled_items():
    published = datetime.now(timezone.utc) - timedelta(days=10)
    item = ItemFeatures(
        url_hash="x",
        date_published=published,
        label=1.0,
        label_date=published + timedelta(days=2),
    )
    assert item.age_days() == pytest.approx(2.0, abs=0.01)


def test_a_removed_picture_is_a_feature_of_its_own():
    """An article posted with a picture that has since been taken down is not
    the article it was, and not the same as one that never had a picture. The
    model can only learn how much that matters if the difference reaches it."""
    items = []
    for i in range(40):
        gone = i % 2 == 0
        items.append(
            ItemFeatures(
                url_hash=f"gone{i}",
                embedding=np.array([0.3, 0.3]),  # constant text for everyone
                has_image=True,
                image_gone=gone,
                # the only thing separating these articles is the dead picture
                label=-1.0 if gone else 1.0,
            )
        )
    model = LinearProbe()
    model.fit(items)

    same_text = np.array([0.3, 0.3])
    intact = ItemFeatures(url_hash="a", embedding=same_text, has_image=True)
    removed = ItemFeatures(
        url_hash="b", embedding=same_text, has_image=True, image_gone=True
    )
    scores, _ = model.predict([intact, removed])
    assert scores[0] > scores[1]


def test_a_removed_picture_is_not_the_same_as_never_having_one():
    """Kept alongside has-image rather than cancelling it: "posted with a
    picture, which is gone" and "never had one" are different articles."""
    text = np.array([0.3, 0.3])
    never = ItemFeatures(url_hash="n", embedding=text, has_image=False)
    removed = ItemFeatures(
        url_hash="r", embedding=text, has_image=True, image_gone=True
    )
    from ranking.models import _aux_vector

    now = datetime.now(timezone.utc)
    assert not np.array_equal(_aux_vector(never, now), _aux_vector(removed, now))


# ---------- the neighbour block ----------


def test_a_neighbours_vote_reaches_the_model():
    """The point of the whole graph, as far as the recommender is concerned:
    how you voted on the articles nearest to this one is evidence about this
    one, separate from what its own embedding says."""
    # Every article carries identical text, so the embedding block is constant
    # and the only thing the model can learn from is the neighbourhood.
    text = np.array([0.4, 0.4])
    items = []
    for i in range(40):
        liked = i % 2 == 0
        items.append(
            ItemFeatures(
                url_hash=f"n{i}",
                embedding=text,
                neighbors=(("liked_anchor", 0.95),)
                if liked
                else (("hated_anchor", 0.95),),
                label=1.0 if liked else -1.0,
            )
        )
    # the two anchors are voted articles of their own
    items.append(ItemFeatures(url_hash="liked_anchor", embedding=text, label=1.0))
    items.append(ItemFeatures(url_hash="hated_anchor", embedding=text, label=-1.0))

    model = LinearProbe()
    model.fit(items)

    near_liked = ItemFeatures(
        url_hash="q1", embedding=text, neighbors=(("liked_anchor", 0.95),)
    )
    near_hated = ItemFeatures(
        url_hash="q2", embedding=text, neighbors=(("hated_anchor", 0.95),)
    )
    scores, _ = model.predict([near_liked, near_hated])
    assert scores[0] > scores[1]


def test_only_real_votes_count_as_a_neighbours_opinion():
    """An unvoted neighbour contributes nothing. It is not a zero vote, and it
    is certainly not the model's own guess about it -- feeding predictions back
    in would have the model learn from its own output."""
    from ranking.models import _neighbor_vector

    labels = {"voted": 1.0}
    item = ItemFeatures(
        url_hash="q",
        neighbors=(("unvoted", 0.99), ("voted", 0.80)),
    )
    vector = _neighbor_vector(item, labels)
    # the unvoted neighbour is closer, but the average is entirely the voted one
    assert vector[0] == pytest.approx(1.0)
    assert vector[1] == pytest.approx(0.80)
    assert vector[2] == 1.0


def test_a_neighbourhood_with_no_votes_is_flagged_not_scored_as_neutral():
    """Zero votes nearby and a neighbourhood that voted zero are different
    things, which is what the present/absent flag is for."""
    from ranking.models import _neighbor_vector

    nothing = _neighbor_vector(
        ItemFeatures(url_hash="q", neighbors=(("unvoted", 0.9),)), {"other": 1.0}
    )
    neutral = _neighbor_vector(
        ItemFeatures(url_hash="q", neighbors=(("voted", 0.9),)), {"voted": 0.0}
    )
    assert list(nothing) == [0.0, 0.0, 0.0]
    assert neutral[2] == 1.0
    assert neutral[0] == pytest.approx(0.0)
    # the flag is what separates them
    assert not np.array_equal(nothing, neutral)


def test_a_neighbour_on_the_far_side_is_not_counted_backwards():
    """A negative similarity means the two articles point away from each other.
    Weighting a vote by it would invert that vote, so it is dropped instead."""
    from ranking.models import _neighbor_vector

    vector = _neighbor_vector(
        ItemFeatures(url_hash="q", neighbors=(("opposite", -0.8),)),
        {"opposite": 1.0},
    )
    assert list(vector) == [0.0, 0.0, 0.0]


def test_the_neighbour_block_sees_only_the_votes_it_was_fitted_on():
    """The leak this feature would otherwise have: built from every vote in the
    feed, a held-out article's own label would arrive in the features of the
    fold predicting it, and cross-validation would report a score the live feed
    could never reproduce."""
    text = np.array([0.4, 0.4])
    fitted = [
        ItemFeatures(url_hash="a", embedding=text, label=1.0),
        ItemFeatures(url_hash="b", embedding=text, label=-1.0),
        ItemFeatures(url_hash="c", embedding=text, label=1.0),
        ItemFeatures(url_hash="d", embedding=text, label=-1.0),
        ItemFeatures(url_hash="e", embedding=text, label=1.0),
    ]
    model = LinearProbe()
    model.fit(fitted)

    # "held_out" carries a label, and a neighbour that was never fitted on
    held_out = ItemFeatures(
        url_hash="held_out",
        embedding=text,
        neighbors=(("unseen", 0.99), ("a", 0.5)),
        label=1.0,
    )
    from ranking.models import _neighbor_vector

    vector = _neighbor_vector(held_out, model.neighbor_labels)
    # only "a" is in the fitted set, so it is the whole of the neighbour signal
    assert vector[0] == pytest.approx(1.0)
    assert vector[1] == pytest.approx(0.5)


def test_an_article_is_never_its_own_neighbour():
    """A self-edge would hand the model the label it is trying to predict."""
    from ranking.models import _neighbor_vector

    vector = _neighbor_vector(
        ItemFeatures(url_hash="self", neighbors=(("self", 1.0),)), {"self": 1.0}
    )
    assert list(vector) == [0.0, 0.0, 0.0]
