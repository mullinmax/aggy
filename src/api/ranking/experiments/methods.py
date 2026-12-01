"""Candidate prediction methods that are not (yet) in the live model zoo.

Each is a `VoteModel`, so anything that proves itself in a replay can be moved
into `ranking.models.all_models` unchanged. Three extra attributes tell the
replay harness how to treat a method:

`calibrated` -- its scores are meant to be read on the vote scale (-1..1). A
method that only produces an ordering (a similarity, a margin) sets this False
and is scored on ranking metrics alone; an error in "votes" would be
meaningless for it.

`scope` -- "feed" methods learn from the feed being replayed. An "account"
method would learn from the votes of every feed the account has; the three
that tried it (kNN, ridge and logistic on all feeds) did worse than their
single-feed versions in two rounds and were dropped, but the replay still
supports the scope.

`heavy` -- slow enough to leave out of a quick run.

The goal every one of these is judged against is the same: put the articles
that will be upvoted first.
"""

from datetime import datetime, timezone
from typing import List, Optional, Sequence, Tuple

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler
from sklearn.svm import SVC

from ranking.models import (
    ItemFeatures,
    KNNEmbeddingModel,
    SVRModel,
    VoteModel,
    _aux_vector,
    _design_matrix,
    _embedding_dim,
    _unit_or_zeros,
)

from . import metrics


def _labels(items: Sequence[ItemFeatures]) -> np.ndarray:
    return np.asarray([float(i.label) for i in items], dtype=float)


def _unit_embeddings(
    items: Sequence[ItemFeatures], dim: int
) -> Tuple[np.ndarray, np.ndarray]:
    """Unit text embeddings as rows, and a mask of which rows have one."""
    rows = np.zeros((len(items), dim))
    present = np.zeros(len(items), dtype=bool)
    for index, item in enumerate(items):
        vector, ok = _unit_or_zeros(item.embedding, dim)
        rows[index] = vector
        present[index] = bool(ok)
    return rows, present


def _as_utc(moment: Optional[datetime]) -> Optional[datetime]:
    if moment is not None and moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment


def _score_from_probability(p: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    scores = np.clip(2.0 * p - 1.0, -1.0, 1.0)
    return scores, np.clip(0.1 + 0.8 * np.abs(scores), 0.0, 1.0)


class ExperimentModel(VoteModel):
    calibrated = True
    scope = "feed"
    heavy = False


# ---------------------------------------------------------------------------
# sanity baseline


class NewestFirstModel(ExperimentModel):
    """No learning at all: the newer the article, the higher it ranks.

    A yardstick like the random model. If a learned method cannot beat simply
    reading the feed in date order, it is not earning its keep."""

    name = "newest_first"
    calibrated = False
    rankable = False

    def fit(self, items):
        pass

    def predict(self, items):
        ages = np.asarray([i.age_days() for i in items], dtype=object)
        known = [a for a in ages if a is not None]
        worst = (max(known) if known else 0.0) + 1.0
        scores = -np.asarray([worst if a is None else a for a in ages], dtype=float)
        return scores, np.full(len(items), 0.05)


class OldestFirstModel(NewestFirstModel):
    """The mirror image: the older the article, the higher it ranks.

    Newest-first came out well below chance on some feeds, which means the
    upvotes there lean old. This puts a number on how far age alone goes."""

    name = "oldest_first"

    def predict(self, items):
        scores, confs = super().predict(items)
        return -scores, confs


# ---------------------------------------------------------------------------
# embedding profiles


class TasteProfileModel(ExperimentModel):
    """One vector for what you upvote and one for what you do not.

    The average embedding of the upvoted articles, and the average of the rest;
    an article scores by how much closer it sits to the first than the second.
    The textbook relevance-feedback profile: nothing to tune, nothing to
    overfit, and it works from the first handful of votes."""

    name = "taste_profile"
    min_labels = 4
    calibrated = False

    def fit(self, items):
        self.dim = _embedding_dim(items, "embedding")
        self.liked = self.other = None
        if not self.dim:
            return
        rows, present = _unit_embeddings(items, self.dim)
        up = metrics.is_upvote(_labels(items)) & present
        rest = ~metrics.is_upvote(_labels(items)) & present
        if up.any():
            self.liked = rows[up].mean(axis=0)
        if rest.any():
            self.other = rows[rest].mean(axis=0)

    def predict(self, items):
        scores = np.zeros(len(items))
        if self.dim:
            rows, _ = _unit_embeddings(items, self.dim)
            if self.liked is not None:
                scores += rows @ self.liked
            if self.other is not None:
                scores -= rows @ self.other
        return scores, np.full(len(items), 0.3)


class _MatrixModel(ExperimentModel):
    """Shared plumbing for methods that learn from the same design matrix the
    live sklearn models use (embeddings, side features, neighbour votes)."""

    use_neighbors = True

    def _prepare(self, items) -> np.ndarray:
        self.now = datetime.now(timezone.utc)
        self.dim = _embedding_dim(items, "embedding")
        self.image_dim = _embedding_dim(items, "image_embedding")
        # the fitted set's own votes only, exactly as in ranking.models: a
        # held-out article's label must not reach the features predicting it
        self.neighbor_labels = (
            {i.url_hash: float(i.label) for i in items if i.label is not None}
            if self.use_neighbors
            else None
        )
        return self._matrix(items)

    def _matrix(self, items) -> np.ndarray:
        return _design_matrix(
            items, self.dim, self.image_dim, self.now, self.neighbor_labels
        )


# ---------------------------------------------------------------------------
# classifiers: predict the upvote itself rather than a number on the vote scale


class _UpvoteClassifier(_MatrixModel):
    """Learn "will this be upvoted?" directly, and rank by that probability."""

    def _build(self):
        raise NotImplementedError

    def _transform_fit(self, X: np.ndarray) -> np.ndarray:
        self.scaler = StandardScaler().fit(X)
        return self.scaler.transform(X)

    def _transform(self, X: np.ndarray) -> np.ndarray:
        return self.scaler.transform(X)

    def fit(self, items):
        X = self._transform_fit(self._prepare(items))
        y = metrics.is_upvote(_labels(items)).astype(int)
        # one class cannot train a classifier; predict its rate instead
        if len(np.unique(y)) < 2:
            self.clf = None
            self.constant = float(y.mean())
            return
        self.clf = self._build().fit(X, y)

    def predict(self, items):
        if self.clf is None:
            return _score_from_probability(np.full(len(items), self.constant))
        X = self._transform(self._matrix(items))
        return _score_from_probability(self.clf.predict_proba(X)[:, 1])


# ---------------------------------------------------------------------------
# tuning


def _time_split(items: Sequence[ItemFeatures], holdout: float = 0.25):
    """The newest quarter of the votes as a validation set, the rest to fit on.
    The same forward-in-time split the replay itself uses, one level down."""
    ordered = sorted(
        items,
        key=lambda i: (
            _as_utc(i.label_date) or datetime.min.replace(tzinfo=timezone.utc)
        ),
    )
    cut = int(round(len(ordered) * (1.0 - holdout)))
    return ordered[:cut], ordered[cut:]


class _TunedModel(ExperimentModel):
    """Pick one setting on an inner forward-in-time split, then fit on all.

    The live models run with settings chosen once, by hand, for no feed in
    particular. This asks the feed's own history which value orders its newest
    votes best."""

    candidates: Sequence[float] = ()

    def _make(self, value) -> VoteModel:
        raise NotImplementedError

    def fit(self, items):
        self.chosen = self.candidates[len(self.candidates) // 2]
        earlier, newest = _time_split(items)
        if len(earlier) >= 8 and len(newest) >= 4:
            actual = _labels(newest)
            best = None
            for value in self.candidates:
                try:
                    model = self._make(value)
                    model.fit(earlier)
                    predicted, _ = model.predict(newest)
                except Exception:
                    continue
                quality = metrics.auc(predicted, actual)
                if quality is None:
                    quality = -metrics.mae(predicted, actual)
                if best is None or quality > best:
                    best, self.chosen = quality, value
        self.model = self._make(self.chosen)
        self.model.fit(items)

    def predict(self, items):
        return self.model.predict(items)


class TunedKNNModel(_TunedModel):
    name = "knn_tuned"
    min_labels = 16
    candidates = (3, 5, 10, 20, 40)

    def _make(self, value):
        return KNNEmbeddingModel(k=int(value))


class TunedSVRModel(_TunedModel):
    """The live SVR with its one stiffness setting chosen per feed."""

    name = "svr_tuned"
    min_labels = 24
    candidates = (0.1, 0.3, 1.0, 3.0, 10.0)

    def _make(self, value):
        return SVRModel(C=float(value))


# ---------------------------------------------------------------------------
# yardsticks and a classifier on the SVR's kernel


class SideFeaturesModel(_UpvoteClassifier):
    """Everything but the content: age, source, author and whether there is a
    picture or media. If this does as well as the models that read the
    article, the embeddings are not what is being learned from."""

    name = "side_features_only"
    min_labels = 8
    use_neighbors = False

    def _matrix(self, items):
        return np.asarray([_aux_vector(i, self.now) for i in items])

    def _build(self):
        return LogisticRegression(C=1.0, max_iter=1000)


class SVCUpvoteModel(_MatrixModel):
    """A support-vector classifier on "will this be upvoted?", ranked by its
    margin. The SVR's kernel, pointed at the question actually being asked."""

    name = "svc_upvote"
    min_labels = 12
    calibrated = False

    def fit(self, items):
        X = self._prepare(items)
        y = metrics.is_upvote(_labels(items)).astype(int)
        self.clf = None
        if len(np.unique(y)) < 2:
            return
        self.scaler = StandardScaler().fit(X)
        self.clf = SVC(kernel="rbf", class_weight="balanced").fit(
            self.scaler.transform(X), y
        )

    def predict(self, items):
        if self.clf is None:
            return np.zeros(len(items)), np.full(len(items), 0.05)
        margin = self.clf.decision_function(self.scaler.transform(self._matrix(items)))
        return margin, np.clip(0.1 + 0.4 * np.abs(margin), 0.0, 1.0)


# ---------------------------------------------------------------------------
# opens: articles you opened and never voted on, read as a quiet "neutral"


class OpensAsNeutralModel(ExperimentModel):
    """kNN that also learns from articles you opened and left unvoted.

    Most of what you look at never gets a vote, and "looked, did not upvote"
    is evidence of a kind. The replay hands this model those articles (via
    `extra_items`, labelled 0) on top of the real votes. It needs opens to
    have been recorded for a while before it can say anything; until then it
    is reported as not having enough data."""

    name = "opens_as_neutral_knn"
    uses_opens = True
    min_opens = 20

    def __init__(self, k: int = 5):
        self.model = KNNEmbeddingModel(k=k)
        self.extra_items: List[ItemFeatures] = []

    def fit(self, items):
        self.model.fit(list(items) + list(self.extra_items))

    def predict(self, items):
        return self.model.predict(items)


def experiment_models() -> List[VoteModel]:
    """Every candidate that is not in the live zoo, cheapest first. The live
    zoo is added by the replay harness, which also builds the methods that
    combine other methods (the live rule, the blends and the picker).

    Kept: svc_upvote (level with the live blend, and the best top-5 hit rate
    in round 3), the age and side-feature yardsticks, and the opens method
    still waiting on enough recorded opens. taste_profile, knn_tuned and
    svr_tuned won a feed or two in round 2 and lost overall in round 3, so
    they are no longer run. Round 3's richer features and the keyword model
    come from `rich`."""
    from .rich import rich_models

    return [
        OldestFirstModel(),
        SideFeaturesModel(),
        SVCUpvoteModel(),
        *rich_models(),
        OpensAsNeutralModel(),
    ]
