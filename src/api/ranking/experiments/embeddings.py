"""Candidate embedding models, for the prediction experiments (round 4).

The live recommender reads one text vector (Ollama, OLLAMA_EMBEDDING_MODEL)
and one picture vector (the image service's own model) per article. This
module asks whether newer models would rank votes better, without touching
either:

* a backfill embeds every article someone has voted on with each candidate
  model and stores the vectors in ``experiment_embeddings``, apart from the
  live ones (see the V35 migration for why they cannot share a column);
* the replay then fits the live blend once per candidate, with that model's
  vectors swapped in for the live ones, plus a few methods that read the
  picture alone, to measure what pictures are worth on their own.
"""

import logging
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import httpx
import numpy as np
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.svm import SVR

from config import config
from db.base import get_db_con
from db.item import ImageEmbedError, ItemLoose, embed_image, embed_text
from db.task_run import (
    KIND_EXPERIMENT_EMBED,
    STATUS_ERROR,
    STATUS_OK,
    finish_run,
    start_run,
)
from ranking.models import (
    ItemFeatures,
    SVRModel,
    SVRPriorBlendModel,
    VoteModel,
    _unit_or_zeros,
)
from utils import get_ollama_connection

TEXT = "text"
IMAGE = "image"

# Context windows smaller than OLLAMA_EMBEDDING_NUM_CTX. A prompt longer than
# the window is halved and retried anyway (see `embed_text`), but starting
# inside it saves the round trips.
_TEXT_CONTEXT = {"mxbai-embed-large": 512, "embeddinggemma": 2048}

# A candidate needs vectors for nearly every article the live model has one
# for, or it would be ranked on an easier (or harder) set than the baseline.
MIN_COVERAGE = 0.9


def candidate_models(kind: str) -> List[str]:
    key = (
        "EXPERIMENT_TEXT_EMBEDDING_MODELS"
        if kind == TEXT
        else "EXPERIMENT_IMAGE_EMBEDDING_MODELS"
    )
    raw = config.get(key, "") or ""
    return [name.strip() for name in str(raw).split(",") if name.strip()]


def slug(model: str) -> str:
    """A model name as part of a method name: no organisation, no punctuation."""
    tail = model.split("/")[-1].lower()
    return re.sub(r"[^a-z0-9]+", "_", tail).strip("_")


# ---------------------------------------------------------------------------
# storage


# Voted articles that still need a vector from `model`. A failed one is
# retried after a pause, up to max_attempts. Pictures are only asked for where
# the live model already has a vector: that is the set the live model is
# measured on, and it skips the pictures already known to be unreachable.
_CANDIDATES_SQL = """
WITH voted AS (
    SELECT item_url_hash, MAX(score_date) AS last_vote
    FROM user_item_votes
    GROUP BY item_url_hash
)
SELECT i.url_hash, i.url, i.image_url, i.content
FROM voted v
JOIN items i ON i.url_hash = v.item_url_hash
LEFT JOIN experiment_embeddings e
    ON e.item_url_hash = i.url_hash AND e.kind = %(kind)s AND e.model = %(model)s
WHERE (e.item_url_hash IS NULL OR (
        e.vector IS NULL
        AND e.attempts < %(max_attempts)s
        AND e.updated_at <= NOW() - INTERVAL '6 hours'))
  AND (%(kind)s = 'text' OR (
        i.image_embeddings IS NOT NULL
        AND i.image_embeddings <> '{}'::jsonb
        AND i.image_gone_at IS NULL))
ORDER BY v.last_vote DESC NULLS LAST
LIMIT %(limit)s
"""


def backfill_candidates(kind: str, model: str, limit: int) -> List[dict]:
    with get_db_con() as cur:
        cur.execute(
            _CANDIDATES_SQL,
            {
                "kind": kind,
                "model": model,
                "limit": limit,
                "max_attempts": config.get_int("EXPERIMENT_EMBED_MAX_ATTEMPTS"),
            },
        )
        return [dict(row) for row in cur.fetchall()]


def save_vector(
    url_hash: str,
    kind: str,
    model: str,
    vector: Optional[List[float]],
    error: Optional[str] = None,
) -> None:
    with get_db_con() as cur:
        cur.execute(
            "INSERT INTO experiment_embeddings "
            "(item_url_hash, kind, model, vector, error, attempts, updated_at) "
            "VALUES (%(h)s, %(kind)s, %(model)s, %(vector)s, %(error)s, "
            "%(failed)s, NOW()) "
            "ON CONFLICT (item_url_hash, kind, model) DO UPDATE SET "
            "vector = EXCLUDED.vector, error = EXCLUDED.error, "
            "attempts = CASE WHEN EXCLUDED.vector IS NULL "
            "  THEN experiment_embeddings.attempts + 1 ELSE 0 END, "
            "updated_at = NOW()",
            {
                "h": url_hash,
                "kind": kind,
                "model": model,
                "vector": vector,
                "error": None if error is None else error[:500],
                "failed": 0 if vector is not None else 1,
            },
        )


def load_vectors(url_hashes: Sequence[str]) -> Dict[str, Dict[str, np.ndarray]]:
    """Every stored candidate vector for these articles, as
    {url_hash: {"text:<model>" | "image:<model>": vector}}."""
    out: Dict[str, Dict[str, np.ndarray]] = {}
    if not url_hashes:
        return out
    with get_db_con() as cur:
        cur.execute(
            "SELECT item_url_hash, kind, model, vector FROM experiment_embeddings "
            "WHERE item_url_hash = ANY(%s) AND vector IS NOT NULL",
            (list(url_hashes),),
        )
        for row in cur.fetchall():
            out.setdefault(row["item_url_hash"], {})[
                f"{row['kind']}:{row['model']}"
            ] = np.asarray(row["vector"], dtype=float)
    return out


# ---------------------------------------------------------------------------
# the backfill


def _ensure_pulled(model: str) -> None:
    """Ollama embeds only with models it already has."""
    ollama = get_ollama_connection()
    try:
        ollama.show(model)
    except Exception:
        logging.info(f"Pulling candidate embedding model {model}...")
        ollama.pull(model)


def _embed_text_row(row: dict, model: str) -> List[float]:
    item = ItemLoose.read(row["url_hash"])
    if item is None:
        raise ValueError("article no longer stored")
    num_ctx = min(
        config.get_int("OLLAMA_EMBEDDING_NUM_CTX"),
        _TEXT_CONTEXT.get(model.split(":")[0], 1 << 20),
    )
    return embed_text(item.embedding_prompt(num_ctx), model, num_ctx, row["url"])


def _embed_image_row(row: dict, model: str) -> List[float]:
    from db.item import embeddable_image_url

    picture = embeddable_image_url(row["image_url"], row["content"], row["url"])
    if not picture:
        raise ImageEmbedError("no embeddable image url")
    return embed_image(picture, model)


def _backfill_model(kind: str, model: str, limit: int) -> Tuple[int, Counter]:
    rows = backfill_candidates(kind, model, limit)
    if not rows:
        return 0, Counter()
    embed: Callable[[dict, str], List[float]]
    if kind == TEXT:
        _ensure_pulled(model)
        embed, workers = _embed_text_row, 1
    else:
        # Loaded (and on first use downloaded) before the batch: a model
        # that cannot be made ready is a problem with the model, not with
        # the pictures, so none of them is marked as failed for it.
        _prepare_image_model(model)
        # the picture download dominates, so a few run at once; the service
        # itself encodes one at a time
        embed, workers = _embed_image_row, 4

    def one(row):
        try:
            return embed(row, model), None
        except Exception as e:
            return None, f"{type(e).__name__}: {e}"

    done = 0
    failures: Counter = Counter()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(one, row): row for row in rows}
        for future in as_completed(futures):
            vector, error = future.result()
            save_vector(futures[future]["url_hash"], kind, model, vector, error)
            if vector is not None:
                done += 1
            else:
                failures[_reason(error)] += 1
    return done, failures


def _reason(error: str) -> str:
    """A failure, shortened so the same cause on different pictures counts
    as one: no URLs, and only the start of the message."""
    return re.sub(r"https?://\S+", "<url>", error)[:90]


class ModelNotReady(Exception):
    pass


# A first download of a large model takes minutes on a home connection.
_PREPARE_TIMEOUT_SECONDS = 30 * 60


def _prepare_image_model(model: str) -> None:
    host = config.get("IMAGE_EMBED_HOST", None)
    port = config.get_int("IMAGE_EMBED_PORT")
    try:
        response = httpx.post(
            f"http://{host}:{port}/prepare",
            json={"model": model},
            timeout=_PREPARE_TIMEOUT_SECONDS,
        )
    except Exception as e:
        raise ModelNotReady(f"image service unreachable ({type(e).__name__})")
    if response.status_code == 404:
        raise ModelNotReady("image service is older than this API; update it")
    if response.status_code != 200:
        try:
            detail = response.json().get("detail")
        except ValueError:
            detail = response.text
        raise ModelNotReady(f"could not load: {str(detail)[:200]}")


def backfill_experiment_embeddings_job() -> None:
    """Embed voted articles with each candidate model, a batch per model.

    No-op when there are no candidates, or no service for their kind."""
    work = []
    if config.get("OLLAMA_HOST", None):
        work += [(TEXT, m) for m in candidate_models(TEXT)]
    if config.get("IMAGE_EMBED_HOST", None):
        work += [(IMAGE, m) for m in candidate_models(IMAGE)]
    if not work:
        return

    limit = config.get_int("EXPERIMENT_EMBED_BATCH_SIZE")
    run_id = None
    parts = []
    any_done = any_failed = False
    for kind, model in work:
        try:
            if not backfill_candidates(kind, model, 1):
                continue
            if run_id is None:
                run_id = start_run(KIND_EXPERIMENT_EMBED)
            done, failures = _backfill_model(kind, model, limit)
        except ModelNotReady as e:
            logging.error(f"Candidate model {model} is not ready: {e}")
            parts.append(f"{model}: not ready, {e}")
            any_failed = True
            continue
        except Exception as e:
            logging.error(f"Candidate embedding with {model} failed: {e}")
            done, failures = 0, Counter({type(e).__name__: 1})
        any_done |= done > 0
        any_failed |= bool(failures)
        parts.append(
            f"{model}: {done} embedded"
            + (
                f", {sum(failures.values())} failed ("
                + ", ".join(f"{n}x {r}" for r, n in failures.most_common(2))
                + ")"
                if failures
                else ""
            )
        )
    if run_id is None:
        return
    summary = "; ".join(parts)
    logging.info(f"Candidate embedding pass: {summary}")
    finish_run(
        run_id, STATUS_ERROR if any_failed and not any_done else STATUS_OK, summary
    )


# ---------------------------------------------------------------------------
# methods


def coverage(items: Sequence[ItemFeatures]) -> Dict[str, float]:
    """For each candidate, the share of the articles the live model has a
    vector for that the candidate has one for too."""
    text_base = [i for i in items if i.embedding is not None]
    image_base = [i for i in items if i.image_embedding is not None]
    out = {}
    for kind, base in ((TEXT, text_base), (IMAGE, image_base)):
        for model in candidate_models(kind):
            key = f"{kind}:{model}"
            have = sum(1 for i in base if key in i.context.get("vectors", {}))
            out[key] = round(have / len(base), 3) if base else 0.0
    return out


class SwappedEmbeddingModel(VoteModel):
    """Another model, fitted with a candidate's vectors in place of the live
    ones (or with a kind of vector left out entirely)."""

    calibrated = True
    scope = "feed"
    heavy = False

    def __init__(
        self,
        make: Callable[[], VoteModel],
        name: str,
        text: Optional[str] = None,
        image: Optional[str] = None,
        drop_text: bool = False,
        drop_image: bool = False,
    ):
        self.make = make
        self.name = name
        self.min_labels = make().min_labels
        self.text, self.image = text, image
        self.drop_text, self.drop_image = drop_text, drop_image

    def _swap(self, items):
        out = []
        for item in items:
            vectors = item.context.get("vectors", {})
            embedding, picture = item.embedding, item.image_embedding
            if self.drop_text:
                embedding = None
            elif self.text is not None:
                embedding = vectors.get(f"{TEXT}:{self.text}")
            if self.drop_image:
                picture = None
            elif self.image is not None and picture is not None:
                # only where the live vector counts: a picture since taken
                # down must not come back through the candidate's copy
                picture = vectors.get(f"{IMAGE}:{self.image}")
            out.append(replace(item, embedding=embedding, image_embedding=picture))
        return out

    def fit(self, items):
        self.model = self.make()
        self.model.fit(self._swap(items))

    def predict(self, items):
        return self.model.predict(self._swap(items))


class PictureOnlyModel(VoteModel):
    """An SVR that sees the picture and nothing else: no words, no source, no
    side facts. Articles without a picture all get the same score, so what it
    adds over chance is what the pictures alone say."""

    calibrated = True
    scope = "feed"
    heavy = False
    min_labels = 12

    def __init__(self, image: Optional[str] = None, name: str = "picture_only"):
        self.image, self.name = image, name

    def _vector(self, item):
        if item.image_embedding is None:
            return None
        if self.image is None:
            return item.image_embedding
        return item.context.get("vectors", {}).get(f"{IMAGE}:{self.image}")

    def _rows(self, items):
        rows = np.zeros((len(items), self.dim + 1))
        for index, item in enumerate(items):
            vector, ok = _unit_or_zeros(self._vector(item), self.dim)
            rows[index, :-1] = vector
            rows[index, -1] = ok
        return rows

    def fit(self, items):
        self.dim = next((len(v) for v in map(self._vector, items) if v is not None), 0)
        y = np.asarray([float(i.label) for i in items])
        self.model = make_pipeline(StandardScaler(), SVR(kernel="rbf"))
        self.model.fit(self._rows(items), y)

    def predict(self, items):
        scores = np.clip(self.model.predict(self._rows(items)), -1.0, 1.0)
        return scores, np.clip(0.1 + 0.8 * np.abs(scores), 0.0, 1.0)


def embedding_models(covered: Optional[Dict[str, float]] = None) -> List[VoteModel]:
    """The round 4 methods. Candidates below MIN_COVERAGE in `covered` are
    left out (they show under not_run); with no `covered`, all are built."""

    def ready(kind, model):
        return covered is None or covered.get(f"{kind}:{model}", 0.0) >= MIN_COVERAGE

    methods: List[VoteModel] = [
        # what each kind of vector is worth, measured by taking it away
        SwappedEmbeddingModel(SVRModel, "svr_without_pictures", drop_image=True),
        SwappedEmbeddingModel(SVRModel, "svr_without_text", drop_text=True),
        PictureOnlyModel(),
    ]
    for model in candidate_models(TEXT):
        if ready(TEXT, model):
            methods.append(
                SwappedEmbeddingModel(
                    SVRPriorBlendModel, f"blend_text_{slug(model)}", text=model
                )
            )
    for model in candidate_models(IMAGE):
        if ready(IMAGE, model):
            methods.append(
                SwappedEmbeddingModel(
                    SVRPriorBlendModel, f"blend_image_{slug(model)}", image=model
                )
            )
            methods.append(PictureOnlyModel(model, f"picture_only_{slug(model)}"))
    return methods


def expected_names() -> List[str]:
    """Every method name `embedding_models` can build with the current
    candidates, for the not_run list."""
    return [m.name for m in embedding_models()]
