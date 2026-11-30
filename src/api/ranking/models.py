"""Vote-prediction models.

Each model learns from the user's past votes (-1..1) on items in a feed and
predicts a (score, confidence) pair for unseen items.

The zoo is kept to what has earned its place. Replays of real votes in the
order they were cast (`ranking.experiments`) compared some forty methods; the
ones here are the ones that ranked upvotes first, plus two yardsticks:

- `random` and `global_mean`, which every real model must beat;
- `knn_embedding`, the nearest voted article, for a feed with a handful of votes;
- `source_prior_knn`, what the user thinks of the source and the author,
  corrected by the nearest voted articles;
- `svr`, support-vector regression on the article, the strongest single model;
- `svr_prior_blend`, the two above averaged, which ranks a feed once it has
  the votes for it (see `LIVE_MODEL_LADDER`);
- `random_forest`, kept for the stats screen and the experiments' strong blend.

Ridge, logistic regression, the source average, gradient boosting and the
neural nets were dropped after two rounds in which none of them beat the SVR
on any feed with a taste to find; the experiments still have their own
variants of the ideas worth another look.

All models consume `ItemFeatures`: the article's text embedding, a separate
image (thumbnail) embedding, scalar side information (source, author, post age,
image/media presence), and how the user voted on the articles nearest to it in
the feed's neighbour graph. The text and image embeddings occupy distinct
blocks in the design matrix, each with its own present/absent flag, so a
picture is weighed independently of the words. When a deployment has no vision
model configured the image block is simply zero-width and the has-image
presence flag carries the signal on its own.
"""

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, List, Optional, Sequence, Tuple

import numpy as np
from sklearn.ensemble import RandomForestRegressor
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.svm import SVR

AUTHOR_BUCKETS = 8
SOURCE_BUCKETS = 16


def _bucket(text: Optional[str], buckets: int) -> Optional[int]:
    # stable across processes, unlike builtin hash() with PYTHONHASHSEED
    if not text:
        return None
    digest = hashlib.blake2b(text.encode(), digest_size=4).digest()
    return int.from_bytes(digest, "big") % buckets


@dataclass
class ItemFeatures:
    url_hash: str
    embedding: Optional[np.ndarray] = None
    image_embedding: Optional[np.ndarray] = None
    source: Optional[str] = None
    author: Optional[str] = None
    date_published: Optional[datetime] = None
    has_image: bool = False
    # The article was published with a picture and that picture has since been
    # taken down (its host answers 410/404). Kept alongside has_image rather
    # than cancelling it: "posted with a picture, which is now gone" and "never
    # had one" are different articles, and how much the difference matters
    # depends on how central the picture was -- which is the model's to learn,
    # not ours to decide.
    image_gone: bool = False
    has_media: bool = False
    # This article's nearest neighbours in the feed, as (item hash, cosine
    # similarity) pairs, best first — read from the stored graph rather than
    # recomputed (see `neighbors.graph`). Only the ones the user actually voted
    # on reach the model; see `_neighbor_vector`.
    neighbors: Tuple[Tuple[str, float], ...] = ()
    label: Optional[float] = None  # user's vote, when known
    label_date: Optional[datetime] = None
    # Facts only the prediction experiments read so far (link domain, title,
    # lengths, how many sources carried it, media kinds): see
    # `ranking.experiments.rich`. Empty in the live path until one of them
    # earns a place there.
    context: dict = field(default_factory=dict)

    def age_days(self, now: Optional[datetime] = None) -> Optional[float]:
        """Age of the post, measured at vote time for labeled items (what the
        user actually saw) and at `now` for candidates."""
        if self.date_published is None:
            return None
        ref = self.label_date or now or datetime.now(timezone.utc)
        published = self.date_published
        if published.tzinfo is None:
            published = published.replace(tzinfo=timezone.utc)
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=timezone.utc)
        return max((ref - published).total_seconds() / 86400.0, 0.0)


# Scalar side-features, ahead of the source and author buckets: post age, an
# unknown-date flag, has-image, has-media, and image-gone.
_AUX_SCALARS = 5


def _aux_vector(item: ItemFeatures, now: datetime) -> np.ndarray:
    """Scalar side-features shared by the parametric models."""
    age = item.age_days(now)
    vec = np.zeros(_AUX_SCALARS + SOURCE_BUCKETS + AUTHOR_BUCKETS)
    vec[0] = np.log1p(age) if age is not None else 0.0
    vec[1] = 1.0 if age is None else 0.0  # unknown-date flag
    vec[2] = 1.0 if item.has_image else 0.0
    vec[3] = 1.0 if item.has_media else 0.0
    vec[4] = 1.0 if item.image_gone else 0.0
    s = _bucket(item.source, SOURCE_BUCKETS)
    if s is not None:
        vec[_AUX_SCALARS + s] = 1.0
    a = _bucket(item.author, AUTHOR_BUCKETS)
    if a is not None:
        vec[_AUX_SCALARS + SOURCE_BUCKETS + a] = 1.0
    return vec


# The neighbour block: a similarity-weighted average of the votes cast on this
# article's nearest neighbours, the closest voted neighbour's similarity, and a
# flag saying whether there was one at all.
_NEIGHBOR_FEATURES = 3


def _neighbor_vector(item: ItemFeatures, labels: Optional[dict]) -> np.ndarray:
    """What the user thought of the articles most like this one.

    Only *real votes* count. Feeding a neighbour's model-predicted score in
    would have the model learn from its own output — the predictions it is
    trained against would be the predictions it produced, and a confident
    mistake would reinforce itself across a whole neighbourhood. An article
    whose neighbours are all unvoted contributes zeros, and the flag is what
    keeps that distinguishable from a neighbourhood that voted zero.

    `labels` is the vote of every article the model was *fitted* on, and
    nothing else. That restriction is the whole reason this is computed here
    rather than loaded with the row: built from every vote in the feed, the
    feature would carry a held-out article's own label into the fold that is
    supposed to be predicting it, and cross-validation would report a score the
    live feed could never reproduce.
    """
    vector = np.zeros(_NEIGHBOR_FEATURES)
    if not labels:
        return vector
    voted = [
        (sim, labels[neighbor_hash])
        for neighbor_hash, sim in item.neighbors
        if neighbor_hash in labels and neighbor_hash != item.url_hash
    ]
    # A neighbour on the far side of the sphere says nothing useful about this
    # article, and weighting by a negative number would invert its vote.
    voted = [(sim, label) for sim, label in voted if sim > 0.0]
    if not voted:
        return vector
    weights = np.asarray([sim for sim, _ in voted], dtype=float)
    votes = np.asarray([label for _, label in voted], dtype=float)
    vector[0] = float(np.dot(weights, votes) / weights.sum())
    vector[1] = float(weights.max())
    vector[2] = 1.0
    return vector


def _unit_or_zeros(vector, dim: int) -> Tuple[np.ndarray, float]:
    """L2-normalize an embedding to a fixed length, or return zeros plus a
    "missing" flag when it's absent or the wrong size."""
    if vector is not None and len(vector) == dim:
        v = np.asarray(vector, dtype=float)
        norm = np.linalg.norm(v)
        if norm > 0:
            return v / norm, 1.0
    return np.zeros(dim), 0.0


def _embedding_or_zeros(item: ItemFeatures, dim: int) -> Tuple[np.ndarray, float]:
    return _unit_or_zeros(item.embedding, dim)


def _embedding_dim(items: Sequence[ItemFeatures], attr: str) -> int:
    """Length of the first present embedding of the given kind, else 0 — so a
    feed with no image embeddings simply contributes a zero-width image block."""
    for item in items:
        vec = getattr(item, attr)
        if vec is not None:
            return len(vec)
    return 0


def _design_matrix(
    items: Sequence[ItemFeatures],
    dim: int,
    image_dim: int,
    now: datetime,
    neighbor_labels: Optional[dict] = None,
) -> np.ndarray:
    """Feature rows: [text embedding | has-text | image embedding | has-image |
    scalar side features | neighbour votes]. Text and image occupy separate
    blocks, each with its own present/absent flag, so the model weighs the
    picture independently of the words (and of the mere has-image flag in the
    side features).

    The neighbour block is the votes on this article's nearest neighbours, and
    it is a genuinely different kind of evidence from the rest: everything
    before it describes the article, while this describes what the user made of
    articles like it. `neighbor_labels` must be the labels of the fitted set
    only — see `_neighbor_vector`."""
    rows = []
    for item in items:
        emb, has_emb = _embedding_or_zeros(item, dim)
        img_emb, has_img_emb = _unit_or_zeros(item.image_embedding, image_dim)
        rows.append(
            np.concatenate(
                [
                    emb,
                    [has_emb],
                    img_emb,
                    [has_img_emb],
                    _aux_vector(item, now),
                    _neighbor_vector(item, neighbor_labels),
                ]
            )
        )
    return np.asarray(rows)


class VoteModel:
    """Interface: fit on labeled items, predict (score, confidence) arrays."""

    name: str = "base"
    min_labels: int = 1
    # Whether this model may be picked to actually order the feed. A model with
    # `rankable = False` still gets cross-validated and reported in the stats UI
    # (as a yardstick to compare the real models against) but is never chosen as
    # the winner.
    rankable: bool = True

    def fit(self, items: Sequence[ItemFeatures]) -> None:
        raise NotImplementedError

    def predict(self, items: Sequence[ItemFeatures]) -> Tuple[np.ndarray, np.ndarray]:
        raise NotImplementedError


class RandomModel(VoteModel):
    """Chance baseline: ignore the features and guess a uniformly random vote in
    [-1, 1]. It learns nothing, so it's the yardstick every real model should
    beat — the stats UI shows it purely so you can see how far ahead the chosen
    model is. Never used to actually rank a feed (`rankable = False`)."""

    name = "random"
    rankable = False

    def __init__(self, seed: int = 0):
        self.seed = seed

    def fit(self, items):
        # Nothing to learn; seed a generator so the cross-validated metrics are
        # reproducible instead of jittering on every recompute.
        self.rng = np.random.default_rng(self.seed)

    def predict(self, items):
        n = len(items)
        scores = self.rng.uniform(-1.0, 1.0, n)
        return scores, np.full(n, 0.05)


class GlobalMeanModel(VoteModel):
    """Baseline: predict the mean of all votes."""

    name = "global_mean"

    def fit(self, items):
        labels = [i.label for i in items]
        self.mean = float(np.mean(labels)) if labels else 0.0

    def predict(self, items):
        n = len(items)
        return np.full(n, self.mean), np.full(n, 0.1)


class KNNEmbeddingModel(VoteModel):
    """Similarity-weighted vote of the k most similar already-voted articles.

    With limited training data this is usually the strongest model: the
    nearest labeled post is simply the best available evidence.
    """

    name = "knn_embedding"
    min_labels = 1

    def __init__(self, k: int = 5):
        self.k = k

    def fit(self, items):
        labeled = [i for i in items if i.embedding is not None]
        self.fallback = float(np.mean([i.label for i in items])) if items else 0.0
        if not labeled:
            self.matrix = None
            return
        dim = len(labeled[0].embedding)
        rows, labels = [], []
        for i in labeled:
            emb, ok = _embedding_or_zeros(i, dim)
            if ok:
                rows.append(emb)
                labels.append(i.label)
        self.matrix = np.asarray(rows) if rows else None
        self.labels = np.asarray(labels) if rows else None
        self.dim = dim

    def predict(self, items):
        scores, confs = [], []
        for item in items:
            if self.matrix is None or item.embedding is None:
                scores.append(self.fallback)
                confs.append(0.05)
                continue
            emb, ok = _embedding_or_zeros(item, self.dim)
            if not ok:
                scores.append(self.fallback)
                confs.append(0.05)
                continue
            sims = self.matrix @ emb  # rows are unit vectors
            k = min(self.k, len(sims))
            top = np.argsort(sims)[-k:]
            top_sims = np.clip(sims[top], 0.0, None)
            top_labels = self.labels[top]
            if top_sims.sum() <= 1e-9:
                scores.append(self.fallback)
                confs.append(0.05)
                continue
            weights = top_sims / top_sims.sum()
            pred = float(np.dot(weights, top_labels))
            # confident when neighbors are close AND agree with each other
            agreement = 1.0 - float(np.dot(weights, np.abs(top_labels - pred))) / 2.0
            confs.append(float(np.clip(top_sims.max() * agreement, 0.0, 1.0)))
            scores.append(pred)
        return np.asarray(scores), np.asarray(confs)


def _unit_rows(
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


class SourcePriorKNNModel(VoteModel):
    """What you think of the source and the author, corrected by content.

    Starts from an average vote per source, shrunk toward the overall average
    when a source has few votes, then does the same for the author with what
    the source left unexplained. Whatever is still unexplained is predicted
    from the nearest voted articles. The matrix models see source and author
    only as hashed buckets, which collide once a feed has more than a few of
    them.

    In a replay of real votes (ranking/experiments) this ranked upvotes above
    the model the old lowest-error bake-off picked, at a few milliseconds a
    fit, and it works from a handful of votes. It ranks a feed until there are
    enough votes for the SVR (see `live_model_name`)."""

    name = "source_prior_knn"
    min_labels = 6

    def __init__(self, shrink: float = 5.0, k: int = 10):
        self.shrink = shrink
        self.k = k

    def _shrunk(self, keys, values) -> dict:
        grouped: dict = {}
        for key, value in zip(keys, values):
            if key:
                grouped.setdefault(key, []).append(value)
        return {
            key: float(np.sum(v) / (len(v) + self.shrink)) for key, v in grouped.items()
        }

    def _prior(self, items) -> np.ndarray:
        return np.asarray(
            [
                self.mean
                + self.by_source.get(i.source, 0.0)
                + self.by_author.get(i.author, 0.0)
                for i in items
            ]
        )

    def fit(self, items):
        labels = np.asarray([float(i.label) for i in items], dtype=float)
        self.mean = float(labels.mean()) if len(labels) else 0.0
        self.by_source = self._shrunk([i.source for i in items], labels - self.mean)
        after_source = labels - np.asarray(
            [self.mean + self.by_source.get(i.source, 0.0) for i in items]
        )
        self.by_author = self._shrunk([i.author for i in items], after_source)
        residual = labels - self._prior(items)
        self.dim = _embedding_dim(items, "embedding")
        self.matrix = None
        if self.dim:
            rows, present = _unit_rows(items, self.dim)
            if present.any():
                self.matrix = rows[present]
                self.residual = residual[present]

    def predict(self, items):
        scores = self._prior(items)
        if self.matrix is not None:
            rows, present = _unit_rows(items, self.dim)
            k = min(self.k, len(self.residual))
            for index in np.flatnonzero(present):
                sims = self.matrix @ rows[index]
                top = np.argpartition(sims, -k)[-k:]
                weights = np.clip(sims[top], 0.0, None)
                total = weights.sum()
                if total <= 1e-9:
                    continue
                # trust the correction more the closer and more numerous the
                # neighbours it came from
                trust = total / (total + 1.0)
                scores[index] += (
                    trust * float(np.dot(weights, self.residual[top])) / total
                )
        scores = np.clip(scores, -1.0, 1.0)
        return scores, np.clip(0.1 + 0.8 * np.abs(scores), 0.0, 1.0)


class _SklearnModel(VoteModel):
    """Adapter: build the design matrix, fit a scikit-learn regressor (behind a
    StandardScaler when the estimator is scale-sensitive), and turn its output
    into a clipped (score, confidence) pair. Subclasses just supply
    `_build_estimator` plus `name`/`min_labels`.

    Confidence is a monotone function of |score|: a prediction near the
    extremes reads as a confident like/dislike, one near zero as a shrug. It's
    a display signal for the "most certain" sort, not a calibrated probability.
    """

    use_scaler = True

    def _build_estimator(self):
        raise NotImplementedError

    def _dim(self, items):
        return _embedding_dim(items, "embedding")

    def fit(self, items):
        self.now = datetime.now(timezone.utc)
        self.dim = self._dim(items)
        self.image_dim = _embedding_dim(items, "image_embedding")
        # Captured at fit time and reused when predicting, so the neighbour
        # block sees exactly the votes this model was trained on -- during
        # cross-validation that is the training fold alone, which is what keeps
        # a held-out article's own label out of the features predicting it.
        self.neighbor_labels = {
            i.url_hash: float(i.label) for i in items if i.label is not None
        }
        X = _design_matrix(
            items, self.dim, self.image_dim, self.now, self.neighbor_labels
        )
        y = np.asarray([i.label for i in items], dtype=float)
        estimator = self._build_estimator()
        self.model = (
            make_pipeline(StandardScaler(), estimator) if self.use_scaler else estimator
        )
        self.model.fit(X, y)

    def predict(self, items):
        X = _design_matrix(
            items, self.dim, self.image_dim, self.now, self.neighbor_labels
        )
        scores = np.clip(self.model.predict(X), -1.0, 1.0)
        confs = np.clip(0.1 + 0.8 * np.abs(scores), 0.0, 1.0)
        return scores, confs


class SVRModel(_SklearnModel):
    """Support-vector regression with an RBF kernel: a non-linear model that
    stays well-behaved on modest data and captures smooth structure the linear
    models can't."""

    name = "svr"
    min_labels = 12

    def __init__(self, C: float = 1.0, epsilon: float = 0.1, gamma: str = "scale"):
        self.C = C
        self.epsilon = epsilon
        self.gamma = gamma

    def _build_estimator(self):
        return SVR(kernel="rbf", C=self.C, epsilon=self.epsilon, gamma=self.gamma)


class RandomForestModel(_SklearnModel):
    """Bagged regression trees over [embedding | side features]. Robust with
    modest data and captures non-linear, feature-interaction structure the
    linear models miss. Trees are scale-invariant, so no scaler."""

    name = "random_forest"
    # above the leave-one-out CV cutoff (40) so it always evaluates with cheap
    # 5-fold; with few votes the simpler models (kNN especially) already win.
    min_labels = 45
    use_scaler = False

    def __init__(
        self,
        n_trees: int = 200,
        max_depth: Optional[int] = None,
        seed: int = 0,
        n_jobs: int = -1,
    ):
        self.n_trees = n_trees
        self.max_depth = max_depth
        self.seed = seed
        # Every core by default (see below). The prediction experiments pass 1:
        # they are a background curiosity, not something the feed is waiting
        # on, and must not take the whole machine.
        self.n_jobs = n_jobs

    def _build_estimator(self):
        return RandomForestRegressor(
            n_estimators=self.n_trees,
            max_depth=self.max_depth,
            min_samples_leaf=1,
            random_state=self.seed,
            # Fit the trees across every core. This is joblib parallelism over
            # independent trees, not BLAS threading, so it does not fight the
            # OPENBLAS/OMP thread pinning the container sets — and it is the
            # difference between ~13s and ~4s per cross-validation pass on a
            # four-core box, for bit-identical predictions.
            n_jobs=self.n_jobs,
        )


class SVRPriorBlendModel(VoteModel):
    """The SVR and the source-and-author prior, each put on a common scale and
    averaged.

    The two read different things: the SVR mostly the article's text, the
    prior what the user makes of where it came from and who wrote it. In the
    third replay of real votes their average ranked upvotes first, and did so
    on every one of the four feeds with enough votes to tell, at the cost of
    the two fits it is made of (well under a second).

    The common scale is each member's spread on votes it did not see: the
    training votes are split in folds and each member predicts the fold it
    was not fitted on. Measuring the spread on the votes a member *was*
    fitted on would flatter the nearest-neighbour correction, which finds
    each training article as its own closest match, and quietly hand the SVR
    most of the say. The final members are then fitted on every vote.

    The blend is mapped back onto the SVR's vote scale, so the predicted score
    the UI shows still reads as a vote."""

    name = "svr_prior_blend"
    min_labels = 12
    folds = 4

    def _members(self):
        return [SVRModel(), SourcePriorKNNModel()]

    def fit(self, items):
        items = list(items)
        n = len(items)
        out_of_fold = np.zeros((2, n))
        order = np.arange(n)
        for fold in range(self.folds):
            held = order[fold :: self.folds]
            if len(held) == 0:
                continue
            kept = np.setdiff1d(order, held)
            for row, member in enumerate(self._members()):
                member.fit([items[i] for i in kept])
                out_of_fold[row, held] = member.predict([items[i] for i in held])[0]
        self.means = out_of_fold.mean(axis=1)
        spreads = out_of_fold.std(axis=1)
        self.spreads = np.where(spreads > 1e-9, spreads, 1.0)
        self.members = self._members()
        for member in self.members:
            member.fit(items)

    def predict(self, items):
        z = np.mean(
            [
                (member.predict(items)[0] - mean) / spread
                for member, mean, spread in zip(self.members, self.means, self.spreads)
            ],
            axis=0,
        )
        scores = np.clip(self.means[0] + z * self.spreads[0], -1.0, 1.0)
        return scores, np.clip(0.1 + 0.8 * np.abs(scores), 0.0, 1.0)


def all_models() -> List[VoteModel]:
    """The model zoo, cheap-and-simple first. `evaluate_models` cross-validates
    each eligible one for the stats screen; which one ranks the feed is the
    fixed rule below, not that comparison."""
    return [
        RandomModel(),
        GlobalMeanModel(),
        KNNEmbeddingModel(),
        SourcePriorKNNModel(),
        SVRModel(),
        SVRPriorBlendModel(),
        RandomForestModel(),
    ]


# Which model ranks a feed.
#
# This used to be whichever model had the lowest error on randomly held-out
# votes (`evaluate_models`, which still reports that comparison). A replay of
# real votes in the order they were cast (ranking/experiments) showed that rule
# picking worse than several fixed choices: it lets a model learn from votes
# cast after the one it predicts, and it rewards a low average error rather
# than getting the upvotes to the top. The SVR ranked best there among single
# models, and a third round found its average with the source-and-author prior
# better still on every feed with a taste to find, so that blend is used once
# there are the votes for the SVR. Below that, the prior alone takes over, and
# below that the nearest voted article is all the evidence there is.
LIVE_MODEL_LADDER = ("svr_prior_blend", "source_prior_knn", "knn_embedding")


def live_model_name(n_labels: int) -> Optional[str]:
    """The model that ranks a feed with this many votes, or None when there
    are too few to rank on at all."""
    by_name = {m.name: m for m in all_models()}
    for name in LIVE_MODEL_LADDER:
        if n_labels >= max(by_name[name].min_labels, 2):
            return name
    return None


@dataclass
class ModelStats:
    model_name: str
    n_labels: int
    mae: Optional[float] = None
    rmse: Optional[float] = None
    sign_accuracy: Optional[float] = None
    chosen: bool = False
    extra: dict = field(default_factory=dict)


def evaluate_models(
    labeled: Sequence[ItemFeatures],
    models: Optional[List[VoteModel]] = None,
    on_progress: Optional[Callable[[int, int, str, int, int], None]] = None,
) -> List[ModelStats]:
    """Cross-validate every eligible model on the labeled items.

    Uses leave-one-out below 40 labels (make the most of scarce votes),
    5-fold above. Models whose `min_labels` isn't met are reported with null
    metrics so the stats UI can show why they're not competing yet.

    `on_progress(model_index, model_count, model_name, folds_done, fold_count)`
    is called as each model comes up and again after every fold it completes.
    This is by far the slowest part of a retrain — a single model can take
    tens of seconds — so the UI's progress bar is driven from here, and the
    per-fold call is what keeps it moving inside one model rather than
    freezing between them.
    """
    models = models if models is not None else all_models()
    n = len(labeled)
    results: List[ModelStats] = []

    def report(index: int, model_name: str, done: int, total: int) -> None:
        if on_progress is not None:
            on_progress(index, len(models), model_name, done, total)

    for index, model in enumerate(models):
        report(index, model.name, 0, 0)
        if n < max(model.min_labels, 2):
            results.append(ModelStats(model_name=model.name, n_labels=n))
            continue

        indices = np.arange(n)
        folds = (
            [np.array([i]) for i in indices]
            if n <= 40
            else np.array_split(np.random.default_rng(0).permutation(indices), 5)
        )

        preds = np.zeros(n)
        try:
            for fold_number, fold in enumerate(folds, start=1):
                if len(fold) == 0:
                    continue
                train = [labeled[i] for i in indices if i not in set(fold)]
                test = [labeled[i] for i in fold]
                model.fit(train)
                scores, _ = model.predict(test)
                preds[fold] = scores
                report(index, model.name, fold_number, len(folds))
        except Exception:
            results.append(ModelStats(model_name=model.name, n_labels=n))
            continue

        actual = np.asarray([i.label for i in labeled])
        errors = np.abs(preds - actual)
        nonzero = actual != 0
        sign_acc = (
            float(np.mean(np.sign(preds[nonzero]) == np.sign(actual[nonzero])))
            if nonzero.any()
            else None
        )
        results.append(
            ModelStats(
                model_name=model.name,
                n_labels=n,
                mae=float(errors.mean()),
                rmse=float(np.sqrt((errors**2).mean())),
                sign_accuracy=sign_acc,
            )
        )

    # pick the winner: lowest MAE among models that both produced metrics and
    # are allowed to rank (the random baseline is reported but never chosen)
    rankable = {m.name for m in models if m.rankable}
    scored = [r for r in results if r.mae is not None and r.model_name in rankable]
    if scored:
        best = min(scored, key=lambda r: r.mae)
        best.chosen = True
    return results


def best_model(stats: List[ModelStats]) -> Optional[str]:
    for s in stats:
        if s.chosen:
            return s.model_name
    return None
