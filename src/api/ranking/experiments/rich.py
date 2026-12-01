"""Round 3: give the proven models more to read, and try a few new kinds.

The live models see an article as its text and image embeddings, its age, a
has-image and a has-media flag, its source and author hashed into 16 and 8
shared slots, and the votes on its nearest neighbours. The database knows a
good deal more than that. This module turns the rest into features and tries
them out, without touching what the app ranks with:

- `targets`: source, author and the link's own domain, each as the average
  vote it has had so far (shrunk toward the feed's average while it has few
  votes). The hashed slots collide once a feed has more than a handful of
  sources, and the domain is not read at all today, which matters for a source
  such as a subreddit or an aggregator that links out to many sites.
- `time`: the hour and weekday the article was published.
- `length`: how long the title, the excerpt and the body are, and whether the
  title asks a question or carries a number.
- `popularity`: how many of the account's sources carried the article, and how
  many copies of it the duplicate detector grouped together.
- `media`: video, gif, gallery and link posts told apart, instead of one flag.

Each group gets an SVR of its own (`svr_plus_<group>`) so a run shows what
each one adds on top of the live SVR, and `svr_rich` and `gradient_boost_rich`
read them all. `text_keywords` is a different kind of model altogether: words
and word pairs from the title and excerpt, which can catch a topic or a name
that an embedding blurs into its neighbours.

The extra facts arrive in `ItemFeatures.context`, filled by the experiment
runner. The title and excerpt are only held in memory for the length of a run
and never leave it: like everything else in a result, what comes out is
scores and counts.
"""

import math
from collections.abc import Sequence
from datetime import datetime, timezone

import numpy as np
from sklearn.decomposition import PCA
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import Ridge
from sklearn.preprocessing import StandardScaler
from sklearn.svm import SVR

from ranking.models import ItemFeatures, _aux_vector, _neighbor_vector

from .methods import ExperimentModel, _labels, _MatrixModel, _unit_embeddings

GROUPS = ("targets", "time", "length", "popularity", "media")

# How many votes a source, author or domain needs before its own average
# counts for as much as the feed's.
TARGET_SHRINK = 5.0


def _ctx(item: ItemFeatures, key: str, default=None):
    return (item.context or {}).get(key, default)


def _log_len(value) -> float:
    return math.log1p(float(value)) if value else 0.0


# ---------------------------------------------------------------------------
# turning the context into numbers


class TargetEncoder:
    """Average vote per source, author and domain, learned from the fitted set.

    A fitted article is encoded from the other folds of the fitted set only
    (out of fold). Encoding it with its own vote included would hand it its
    label. Leaving out just its own vote (leave one out, what round 3 did) is
    worse than it sounds: within one source, an upvoted article then always
    sees a lower average than a downvoted one, so the encoding points the
    wrong way in training and a model that learns that (boosted trees did, at
    0.51 AUC) is lost on articles it has not seen. Whole folds held out break
    that link."""

    KEYS = ("source", "author", "domain")

    def __init__(self, shrink: float = TARGET_SHRINK, folds: int = 5):
        self.shrink = shrink
        self.folds = folds

    @staticmethod
    def _key(item: ItemFeatures, key: str) -> str | None:
        if key == "domain":
            return _ctx(item, "domain")
        return getattr(item, key)

    def fit(self, items: Sequence[ItemFeatures]) -> "TargetEncoder":
        labels = _labels(items)
        self.mean = float(labels.mean()) if len(labels) else 0.0
        # each fitted article's fold, and every key's totals per fold
        self.fold_of = {item.url_hash: i % self.folds for i, item in enumerate(items)}
        self.sums: dict[str, dict[str, float]] = {}
        self.counts: dict[str, dict[str, int]] = {}
        self.fold_sums: dict[str, dict[tuple, float]] = {}
        self.fold_counts: dict[str, dict[tuple, int]] = {}
        for key in self.KEYS:
            sums: dict[str, float] = {}
            counts: dict[str, int] = {}
            fold_sums: dict[tuple, float] = {}
            fold_counts: dict[tuple, int] = {}
            for item, label in zip(items, labels):
                value = self._key(item, key)
                if value:
                    fold = (value, self.fold_of[item.url_hash])
                    sums[value] = sums.get(value, 0.0) + (label - self.mean)
                    counts[value] = counts.get(value, 0) + 1
                    fold_sums[fold] = fold_sums.get(fold, 0.0) + (label - self.mean)
                    fold_counts[fold] = fold_counts.get(fold, 0) + 1
            self.sums[key], self.counts[key] = sums, counts
            self.fold_sums[key], self.fold_counts[key] = fold_sums, fold_counts
        return self

    def transform(
        self, items: Sequence[ItemFeatures], own_labels: bool = False
    ) -> np.ndarray:
        """One row per article: for each key, the encoded average and the log
        of how many votes it rests on. `own_labels` is True for the fitted set,
        whose articles are then encoded from the other folds only."""
        out = np.zeros((len(items), 2 * len(self.KEYS)))
        for row, item in enumerate(items):
            for col, key in enumerate(self.KEYS):
                value = self._key(item, key)
                if not value or value not in self.counts[key]:
                    continue
                total = self.sums[key][value]
                count = self.counts[key][value]
                if own_labels and item.url_hash in self.fold_of:
                    fold = (value, self.fold_of[item.url_hash])
                    total -= self.fold_sums[key].get(fold, 0.0)
                    count -= self.fold_counts[key].get(fold, 0)
                out[row, 2 * col] = total / (count + self.shrink)
                out[row, 2 * col + 1] = math.log1p(count)
        return out


def _time_block(item: ItemFeatures) -> list[float]:
    published = item.date_published
    if published is None:
        return [0.0, 0.0, 0.0, 0.0, 1.0]
    if published.tzinfo is None:
        published = published.replace(tzinfo=timezone.utc)
    published = published.astimezone(timezone.utc)
    hour = (published.hour + published.minute / 60.0) / 24.0
    day = published.weekday() / 7.0
    return [
        math.sin(2 * math.pi * hour),
        math.cos(2 * math.pi * hour),
        math.sin(2 * math.pi * day),
        math.cos(2 * math.pi * day),
        0.0,
    ]


def _length_block(item: ItemFeatures) -> list[float]:
    title = _ctx(item, "title") or ""
    return [
        _log_len(len(title)),
        _log_len(_ctx(item, "excerpt_chars")),
        _log_len(_ctx(item, "content_chars")),
        1.0 if "?" in title else 0.0,
        1.0 if any(ch.isdigit() for ch in title) else 0.0,
    ]


def _popularity_block(item: ItemFeatures) -> list[float]:
    return [
        _log_len(_ctx(item, "source_count")),
        _log_len(_ctx(item, "duplicate_count")),
    ]


def _media_block(item: ItemFeatures) -> list[float]:
    kinds = _ctx(item, "media_kinds") or {}
    images = kinds.get("image", 0)
    return [
        1.0 if kinds.get("video") else 0.0,
        1.0 if kinds.get("gif") else 0.0,
        1.0 if images >= 2 else 0.0,  # a gallery
        1.0 if kinds.get("link") else 0.0,
    ]


_BLOCKS = {
    "time": _time_block,
    "length": _length_block,
    "popularity": _popularity_block,
    "media": _media_block,
}


def side_features(
    items: Sequence[ItemFeatures],
    groups: Sequence[str],
    encoder: TargetEncoder | None = None,
    own_labels: bool = False,
) -> np.ndarray:
    """The chosen groups' columns, one row per article."""
    parts = []
    if "targets" in groups and encoder is not None:
        parts.append(encoder.transform(items, own_labels=own_labels))
    for group in groups:
        if group in _BLOCKS:
            parts.append(np.asarray([_BLOCKS[group](i) for i in items], dtype=float))
    if not parts:
        return np.zeros((len(items), 0))
    return np.hstack(parts)


def feature_rows(items: Sequence[ItemFeatures]) -> dict[str, np.ndarray]:
    """Every plain (non-learned) feature as a named column, for the per-feed
    report of which ones go with an upvote on their own."""
    named: dict[str, list[float]] = {}
    labels = (
        ["publish_hour_sin", "publish_hour_cos", "weekday_sin", "weekday_cos", None]
        + ["title_length", "excerpt_length", "body_length", "title_question"]
        + ["title_number", "sources_carrying", "duplicate_copies"]
        + ["video", "gif", "gallery", "link_post"]
    )
    for item in items:
        values = (
            _time_block(item)
            + _length_block(item)
            + _popularity_block(item)
            + _media_block(item)
        )
        for name, value in zip(labels, values):
            if name:
                named.setdefault(name, []).append(value)
    age = [item.age_days() for item in items]
    named["age"] = [a if a is not None else np.nan for a in age]
    named["has_image"] = [1.0 if i.has_image else 0.0 for i in items]
    return {name: np.asarray(v, dtype=float) for name, v in named.items()}


# ---------------------------------------------------------------------------
# the models


class RichSVRModel(_MatrixModel):
    """The live SVR's design matrix plus the chosen groups of new features."""

    min_labels = 12

    def __init__(self, groups: Sequence[str], name: str):
        self.groups = tuple(groups)
        self.name = name

    def _rich(self, items, own_labels: bool) -> np.ndarray:
        return np.hstack(
            [
                self._matrix(items),
                side_features(items, self.groups, self.encoder, own_labels),
            ]
        )

    def fit(self, items):
        self._prepare(items)
        self.encoder = TargetEncoder().fit(items) if "targets" in self.groups else None
        X = self._rich(items, own_labels=True)
        self.scaler = StandardScaler().fit(X)
        self.model = SVR(kernel="rbf").fit(self.scaler.transform(X), _labels(items))

    def predict(self, items):
        X = self._rich(items, own_labels=False)
        scores = np.clip(self.model.predict(self.scaler.transform(X)), -1.0, 1.0)
        return scores, np.clip(0.1 + 0.8 * np.abs(scores), 0.0, 1.0)


class RichGradientBoostModel(ExperimentModel):
    """Gradient-boosted trees on everything: the text embedding squeezed to a
    few directions, the live side features, the neighbours' votes and every
    new group. Trees can find interactions a kernel smooths over, such as a
    source that is only liked in the morning or only for long reads."""

    name = "gradient_boost_rich"
    min_labels = 30
    components = 16

    def _matrix(self, items, own_labels: bool) -> np.ndarray:
        rows, _ = _unit_embeddings(items, self.dim)
        text = (
            self.pca.transform(rows)
            if self.pca is not None
            else np.zeros((len(items), 0))
        )
        aux = np.asarray([_aux_vector(i, self.now)[:5] for i in items])
        neighbors = np.asarray(
            [_neighbor_vector(i, self.neighbor_labels) for i in items]
        )
        side = side_features(items, GROUPS, self.encoder, own_labels)
        return np.hstack([text, aux, neighbors, side])

    def fit(self, items):
        from ranking.models import _embedding_dim

        self.now = datetime.now(timezone.utc)
        self.dim = _embedding_dim(items, "embedding")
        self.neighbor_labels = {
            i.url_hash: float(i.label) for i in items if i.label is not None
        }
        self.encoder = TargetEncoder().fit(items)
        self.pca = None
        if self.dim:
            rows, present = _unit_embeddings(items, self.dim)
            n = min(self.components, int(present.sum()) - 1, self.dim)
            if n >= 2:
                self.pca = PCA(n_components=n, random_state=0).fit(rows[present])
        self.model = HistGradientBoostingRegressor(
            max_iter=150,
            learning_rate=0.05,
            max_leaf_nodes=15,
            min_samples_leaf=max(5, len(items) // 40),
            l2_regularization=1.0,
            random_state=0,
        ).fit(self._matrix(items, own_labels=True), _labels(items))

    def predict(self, items):
        scores = np.clip(
            self.model.predict(self._matrix(items, own_labels=False)), -1.0, 1.0
        )
        return scores, np.clip(0.1 + 0.8 * np.abs(scores), 0.0, 1.0)


class KeywordModel(ExperimentModel):
    """Words and word pairs from the title and excerpt, weighted by how rare
    they are, in a regularised linear model of the vote.

    An embedding places an article near others about the same broad subject,
    which is exactly what fails when the liked and the disliked share a
    subject and differ in a name, a product or a phrase. Words keep those
    apart. Its scores only order articles."""

    name = "text_keywords"
    calibrated = False
    min_labels = 20

    @staticmethod
    def _text(item: ItemFeatures) -> str:
        return " ".join(
            part for part in (_ctx(item, "title"), _ctx(item, "excerpt")) if part
        )

    def fit(self, items):
        texts = [self._text(i) for i in items]
        if sum(1 for t in texts if t) < self.min_labels:
            raise ValueError("too few articles with text")
        self.vectorizer = TfidfVectorizer(
            ngram_range=(1, 2),
            min_df=2,
            max_features=20000,
            sublinear_tf=True,
            strip_accents="unicode",
        )
        X = self.vectorizer.fit_transform(texts)
        self.model = Ridge(alpha=3.0).fit(X, _labels(items))

    def predict(self, items):
        X = self.vectorizer.transform([self._text(i) for i in items])
        scores = self.model.predict(X)
        return scores, np.full(len(items), 0.1)


def rich_models() -> list[ExperimentModel]:
    """The SVR with the learned source, author and domain averages, the SVR
    and the trees with every new fact, and the keyword model.

    Round 3 gave each other group (time, length, popularity, media) an SVR of
    its own; none moved it by more than 0.005 AUC, so only `targets`, whose
    encoding was flawed in that round, gets a second look on its own."""
    return [
        RichSVRModel(("targets",), "svr_plus_targets"),
        RichSVRModel(GROUPS, "svr_rich"),
        RichGradientBoostModel(),
        KeywordModel(),
    ]


# ---------------------------------------------------------------------------
# which plain features go with an upvote, per feed


def feature_signal(items: Sequence[ItemFeatures]) -> dict[str, float | None]:
    """For each plain feature, how well it orders this feed's votes on its
    own: the AUC of ranking by it, folded so that 0.5 means no signal and
    0.6 means a modest one whichever way it points. Hour and weekday are
    circular, so each is scored as the better of its two components."""
    from . import metrics

    labels = _labels(items)
    if len(labels) < 20 or not metrics.is_upvote(labels).any():
        return {}
    out: dict[str, float | None] = {}
    for name, column in feature_rows(items).items():
        mask = ~np.isnan(column)
        if mask.sum() < 20 or np.nanstd(column) < 1e-12:
            out[name] = None
            continue
        value = metrics.auc(column[mask], labels[mask])
        out[name] = None if value is None else round(max(value, 1.0 - value), 4)
    for pair, (a, b) in {
        "publish_hour": ("publish_hour_sin", "publish_hour_cos"),
        "weekday": ("weekday_sin", "weekday_cos"),
    }.items():
        values = [v for v in (out.pop(a, None), out.pop(b, None)) if v is not None]
        out[pair] = max(values) if values else None
    return out


def context_coverage(items: Sequence[ItemFeatures]) -> dict[str, float | None]:
    """Share of the voted articles that carry each new fact."""
    n = len(items)
    if not n:
        return {}

    def share(test) -> float:
        return round(sum(1 for i in items if test(i)) / n, 4)

    return {
        "domain": share(lambda i: bool(_ctx(i, "domain"))),
        "author": share(lambda i: bool(i.author)),
        "title": share(lambda i: bool(_ctx(i, "title"))),
        "excerpt": share(lambda i: bool(_ctx(i, "excerpt_chars"))),
        "body": share(lambda i: bool(_ctx(i, "content_chars"))),
        "publish_date": share(lambda i: i.date_published is not None),
        "duplicates": share(lambda i: (_ctx(i, "duplicate_count") or 0) > 1),
        "several_sources": share(lambda i: (_ctx(i, "source_count") or 0) > 1),
        "media": share(lambda i: bool(_ctx(i, "media_kinds"))),
        "distinct_domains": len(
            {_ctx(i, "domain") for i in items if _ctx(i, "domain")}
        ),
        "distinct_sources": len({i.source for i in items if i.source}),
        "distinct_authors": len({i.author for i in items if i.author}),
    }
