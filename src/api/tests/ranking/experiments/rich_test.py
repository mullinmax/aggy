"""Round 3's richer features, new model kinds and combiners, checked on
feeds whose answer is planted by hand."""

from datetime import datetime, timedelta, timezone

import numpy as np
from ranking.experiments import replay
from ranking.experiments.methods import ExperimentModel
from ranking.experiments.rich import (
    KeywordModel,
    RichSVRModel,
    TargetEncoder,
    context_coverage,
    feature_signal,
)
from ranking.models import ItemFeatures

START = datetime(2026, 1, 1, tzinfo=timezone.utc)
NO_REST = dict(rest_fraction=0.0)


def _item(index, label=None, embedding=None, **context):
    return ItemFeatures(
        url_hash=f"item-{index}",
        embedding=np.asarray(embedding if embedding is not None else [1.0, 0.0]),
        source=context.pop("source", "one source"),
        author=context.pop("author", None),
        date_published=context.pop("published", START + timedelta(hours=index)),
        label=label,
        label_date=START + timedelta(hours=index + 1),
        context=context,
    )


def test_a_target_encoding_never_hands_an_article_its_own_vote():
    """An article from a domain nothing else came from must learn nothing
    about itself from its own label."""
    items = [_item(0, 1.0, domain="lonely.example")] + [
        _item(i, -1.0, domain="busy.example") for i in range(1, 6)
    ]
    encoder = TargetEncoder().fit(items)
    own = encoder.transform(items, own_labels=True)
    domain_col = 2 * TargetEncoder.KEYS.index("domain")
    assert own[0, domain_col] == 0.0
    # an unseen article from that domain is told about the vote
    fresh = encoder.transform([_item(9, domain="lonely.example")])
    assert fresh[0, domain_col] > 0.0


def test_a_fitted_encoding_does_not_point_against_its_own_vote():
    """One domain, votes alternating. Leaving out only an article's own vote
    gives every upvote a lower average than every downvote, a perfect
    backwards signal for a model to learn. Out of fold, it is not there."""
    items = [_item(i, 1.0 if i % 2 else -1.0, domain="one.example") for i in range(60)]
    encoder = TargetEncoder().fit(items)
    column = encoder.transform(items, own_labels=True)[
        :, 2 * TargetEncoder.KEYS.index("domain")
    ]
    labels = np.asarray([i.label for i in items])
    # leaving out only the own vote puts every upvote below every downvote
    assert column[labels > 0].min() >= column[labels < 0].max() - 1e-9


def test_the_domain_reaches_the_svr_when_everything_else_is_the_same():
    """Same text, same source: only the link's domain tells the liked from the
    disliked, which the live SVR cannot see and svr_plus_targets can."""
    items = [
        _item(
            i, 1.0 if i % 2 else -1.0, domain="good.example" if i % 2 else "bad.example"
        )
        for i in range(40)
    ]
    model = RichSVRModel(("targets",), "svr_plus_targets")
    model.fit(items)
    scores, _ = model.predict(
        [_item(100, domain="good.example"), _item(101, domain="bad.example")]
    )
    assert scores[0] > scores[1]


def test_the_keyword_model_tells_apart_what_the_embedding_cannot():
    items = [
        _item(
            i, 1.0 if i % 2 else -1.0, title=f"{'rust' if i % 2 else 'golang'} news {i}"
        )
        for i in range(40)
    ]
    model = KeywordModel()
    model.fit(items)
    scores, _ = model.predict(
        [_item(100, title="rust release"), _item(101, title="golang release")]
    )
    assert scores[0] > scores[1]


def test_feature_signal_finds_a_planted_hour_and_ignores_the_rest():
    items = []
    for i in range(80):
        liked = i % 2 == 0
        published = START + timedelta(days=i, hours=8 if liked else 20)
        items.append(_item(i, 1.0 if liked else -1.0, published=published, title="t"))
    signal = feature_signal(items)
    assert signal["publish_hour"] > 0.9
    # every title is the same length, so it says nothing
    assert signal["title_length"] is None


def test_coverage_counts_without_naming():
    items = [_item(i, 1.0, domain=f"d{i % 3}.example", title="x") for i in range(9)]
    found = context_coverage(items)
    assert found["domain"] == 1.0 and found["distinct_domains"] == 3
    assert not any(isinstance(v, str) for v in found.values())


class _Fixed(ExperimentModel):
    """Ranks by a planted column: the label itself (an oracle), or noise."""

    calibrated = False

    def __init__(self, name, oracle):
        self.name, self.oracle = name, oracle

    def fit(self, items):
        self.rng = np.random.default_rng(len(items))

    def predict(self, items):
        if self.oracle:
            scores = np.asarray([float(i.context["truth"]) for i in items])
        else:
            scores = self.rng.normal(size=len(items))
        return scores, np.zeros(len(items))


def _feed(n=200):
    rng = np.random.default_rng(1)
    items = []
    for i in range(n):
        label = float(rng.choice([-1.0, 1.0]))
        items.append(_item(i, label, embedding=rng.normal(size=4), truth=label))
    return items


def test_the_keyword_blend_needs_all_three_members():
    feed = _feed(n=120)
    trio = [
        _Fixed("svr", oracle=False),
        _Fixed("source_prior_knn", oracle=False),
        _Fixed("text_keywords", oracle=True),
    ]
    blocks = replay.replay_feed(feed, trio, replay.ReplayConfig(**NO_REST))
    assert all(replay.BLEND_SVR_PRIOR_KEYWORDS in b.predictions for b in blocks)
    blocks = replay.replay_feed(feed, trio[:2], replay.ReplayConfig(**NO_REST))
    assert not any(replay.BLEND_SVR_PRIOR_KEYWORDS in b.predictions for b in blocks)
