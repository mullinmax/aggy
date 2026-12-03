"""Train vote-prediction models for a feed and cache predictions.

Three operations, deliberately separate, because they cost wildly different
amounts:

`rank_feed` is a retrain. It fits the model the live rule names for this many
votes (`ranking.models.live_model_name`) on all labels and writes a predicted
score + confidence to every item in the feed. That is one fit, and it runs
whenever the votes it learns from have changed.

`rank_feed(bakeoff=True)` does the same after cross-validating every model on
the feed's votes and persisting the per-model stats for the stats UI. The
comparison no longer decides which model ranks the feed, and cross-validating
the zoo is by far the slowest thing the API does, so it only happens when the
user asks for it.

`score_feed` is the cheap pass. It re-fits the model the stats table already
chose and scores only the articles that have never been scored. Ingesting a
new article needs nothing more than this: the model is not stale, the article
is simply unknown to it.

`feed/items` sorts read straight from the cached columns either way.
"""

import json
import logging
from typing import List, Optional

from psycopg2.extras import execute_values

from db.base import get_db_con
from db.feed import HAS_IMAGE_SQL, Feed
from db.task_run import KIND_FEED_SCORING, KIND_FEED_TRAINING, task_run
from neighbors.search import parse_embedding
from utils import is_playable_media_url
from . import progress
from .models import (
    LIVE_MODEL_LADDER,
    ItemFeatures,
    ModelStats,
    VoteModel,
    all_models,
    evaluate_models,
)

MIN_LABELS_TO_RANK = 3


def _effective_label(vote, list_added_at):
    """Fold list membership into the training label.

    Adding an item to a list counts as an extra positive vote: it lifts the
    label by one upvote (clamped to the +1..-1 vote scale). An unvoted but
    listed item therefore reads as an upvote; a downvoted-but-listed one lands
    back at neutral.
    """
    if list_added_at is None:
        return vote
    base = 0.0 if vote is None else float(vote)
    return max(-1.0, min(1.0, base + 1.0))


def _row_to_features(row, neighbors: Optional[dict] = None) -> ItemFeatures:
    media = row.get("media")
    if isinstance(media, str):
        try:
            media = json.loads(media)
        except (TypeError, ValueError):
            media = None
    list_added_at = row.get("list_added_at")
    # YouTube links and direct video files play inline in the UI without a
    # stored media entry, so count them as media for scoring too.
    has_media = bool(media) or is_playable_media_url(row.get("url"))
    # the preview image the card shows: image_url, or failing that the
    # first <img> in the content (has_preview_image, computed in SQL so
    # training doesn't pull every article's body just to look for one)
    has_image = bool(row.get("image_url") or row.get("has_preview_image"))
    image_gone = bool(row.get("image_gone_at"))
    # An image vector only counts while it describes a picture the article
    # still shows. One left on a row whose picture was removed, or whose
    # host has said the picture is gone, would have the model go on scoring
    # pixels nobody can see; the has-image and image-gone flags already say
    # everything that is still true about the picture.
    image_embedding = (
        parse_embedding(row.get("image_embeddings"))
        if has_image and not image_gone
        else None
    )
    return ItemFeatures(
        url_hash=row["url_hash"],
        embedding=parse_embedding(row.get("embeddings")),
        image_embedding=image_embedding,
        neighbors=tuple((neighbors or {}).get(row["url_hash"], ())),
        source=row.get("source_name"),
        author=row.get("author"),
        date_published=row.get("date_published"),
        has_image=has_image,
        image_gone=image_gone,
        has_media=has_media,
        label=_effective_label(row.get("vote"), list_added_at),
        # an unvoted-but-listed item is labelled as of when it was listed
        label_date=row.get("vote_date") or list_added_at,
    )


# Votes are shared across feeds: the label for an item comes from the user's
# latest vote on it in *any* feed (the user_item_votes view), not just this
# feed. So an upvote cast in one feed trains every feed the item appears in.
_FEED_ITEMS_SQL = (
    "SELECT i.url_hash, i.url, i.author, i.date_published, i.image_url, i.media, "
    "i.image_gone_at, (" + HAS_IMAGE_SQL + ") AS has_preview_image, "
    "i.embeddings, i.image_embeddings, v.score AS vote, v.score_date AS vote_date, ("
    " SELECT s.name FROM source_items si"
    " JOIN sources s ON s.user_hash = si.user_hash"
    "  AND s.feed_hash = si.feed_hash AND s.name_hash = si.source_hash"
    " WHERE si.user_hash = c.user_hash AND si.feed_hash = c.feed_hash"
    "  AND si.item_url_hash = c.item_url_hash LIMIT 1) AS source_name, ("
    # earliest time this item was added to any of the user's lists; a listed
    # item counts as an extra positive vote (see _effective_label)
    " SELECT MIN(li.added_at) FROM list_items li"
    " WHERE li.user_hash = c.user_hash"
    "  AND li.item_url_hash = c.item_url_hash) AS list_added_at "
    "FROM feed_items c "
    "JOIN items i ON i.url_hash = c.item_url_hash "
    "LEFT JOIN user_item_votes v ON v.user_hash = c.user_hash "
    " AND v.item_url_hash = c.item_url_hash "
    "WHERE c.user_hash = %s AND c.feed_hash = %s"
)


# The labeled subset, for training. A feed holds thousands of articles and
# each carries a full embedding vector, so pulling the lot to learn from a few
# dozen votes is most of what a retrain used to spend its time on — and all of
# it was wasted before a winner was even chosen.
_LABELED_ONLY_SQL = (
    " AND (v.score IS NOT NULL OR EXISTS (SELECT 1 FROM list_items li"
    "  WHERE li.user_hash = c.user_hash"
    "   AND li.item_url_hash = c.item_url_hash))"
)


# The never-scored subset, for the cheap pass. An ingest tick adds a handful of
# articles to a feed that already holds thousands; scoring them means reading
# them, not the whole feed again.
_UNSCORED_ONLY_SQL = " AND c.predicted_at IS NULL"


def _load_neighbors(cur, feed: Feed, url_hashes: List[str]) -> dict:
    """Each article's nearest neighbours in this feed, best first.

    Forward edges only: those are the node's own list of its nearest, which is
    what the feature is about. The reverse edges (everything that named *it*)
    are how the walk stays connected, and there can be hundreds of them on a
    popular article -- they say that article is central, not that these are its
    nearest.

    An article nothing has linked yet is simply absent, and contributes a zero
    neighbour block. That is the normal state for the first pass after ingest,
    which is why the block carries a present/absent flag of its own.
    """
    if not url_hashes:
        return {}
    cur.execute(
        "SELECT item_url_hash, neighbor_url_hash, similarity FROM item_neighbors "
        "WHERE user_hash = %s AND feed_hash = %s AND item_url_hash = ANY(%s) "
        "ORDER BY item_url_hash, similarity DESC, neighbor_url_hash",
        (feed.user_hash, feed.name_hash, list(url_hashes)),
    )
    neighbors: dict = {}
    for row in cur.fetchall():
        neighbors.setdefault(row["item_url_hash"], []).append(
            (row["neighbor_url_hash"], float(row["similarity"]))
        )
    return neighbors


def load_item_features(feed: Feed, url_hash: str) -> Optional[ItemFeatures]:
    """One article's features, without reading the feed it sits in.

    Explaining a single recommendation needs the votes (to fit the model) and
    the one article being explained -- not the thousands of others, each
    carrying a full embedding vector. Asking for the whole feed to reach one
    row is most of what looking at an explanation used to cost.
    """
    with get_db_con() as cur:
        cur.execute(
            _FEED_ITEMS_SQL + " AND c.item_url_hash = %s",
            (feed.user_hash, feed.name_hash, url_hash),
        )
        row = cur.fetchone()
        if row is None:
            return None
        neighbors = _load_neighbors(cur, feed, [row["url_hash"]])
    return _row_to_features(row, neighbors)


def load_feed_features(
    feed: Feed, labeled_only: bool = False, unscored_only: bool = False
) -> List[ItemFeatures]:
    """Every article in the feed as model features.

    `labeled_only` keeps just the ones the user has voted on or listed — the
    rows training actually learns from. The full set is only needed once a
    model has been picked and the feed is being scored.

    `unscored_only` keeps just the ones that have never been scored, which is
    what `score_feed` applies an already-chosen model to.

    The two are mutually exclusive: the labeled rows are the ones training
    reads and the unscored rows are the ones scoring writes, and no caller
    wants the intersection.
    """
    if labeled_only and unscored_only:
        raise ValueError("labeled_only and unscored_only are mutually exclusive")
    sql = _FEED_ITEMS_SQL
    if labeled_only:
        sql += _LABELED_ONLY_SQL
    elif unscored_only:
        sql += _UNSCORED_ONLY_SQL
    with get_db_con() as cur:
        cur.execute(sql, (feed.user_hash, feed.name_hash))
        rows = cur.fetchall()
        neighbors = _load_neighbors(cur, feed, [row["url_hash"] for row in rows])
    return [_row_to_features(row, neighbors) for row in rows]


def save_model_stats(feed: Feed, stats: List[ModelStats]) -> None:
    """Persist a full run's per-model stats, and only those.

    A run is authoritative about the zoo it ran: rows naming a model this
    build no longer has are dropped rather than left behind. One of them
    carrying `chosen` would otherwise name a model nothing can fit, which
    `score_feed` reads as "retrain" on every single pass.
    """
    with get_db_con() as cur:
        cur.execute(
            "DELETE FROM ranking_model_stats "
            "WHERE user_hash = %s AND feed_hash = %s "
            "AND model_name <> ALL(%s)",
            (feed.user_hash, feed.name_hash, [s.model_name for s in stats]),
        )
        for s in stats:
            cur.execute(
                "INSERT INTO ranking_model_stats (user_hash, feed_hash, "
                "model_name, n_labels, mae, rmse, sign_accuracy, chosen, "
                "computed_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW()) "
                "ON CONFLICT (user_hash, feed_hash, model_name) DO UPDATE SET "
                "n_labels = EXCLUDED.n_labels, mae = EXCLUDED.mae, "
                "rmse = EXCLUDED.rmse, sign_accuracy = EXCLUDED.sign_accuracy, "
                "chosen = EXCLUDED.chosen, computed_at = EXCLUDED.computed_at",
                (
                    feed.user_hash,
                    feed.name_hash,
                    s.model_name,
                    s.n_labels,
                    s.mae,
                    s.rmse,
                    s.sign_accuracy,
                    s.chosen,
                ),
            )


def save_live_choice(
    feed: Feed,
    model_name: Optional[str],
    n_labels: int,
    measured: Optional[ModelStats] = None,
) -> None:
    """Record which model now ranks the feed, without a bake-off.

    The per-model error figures from the last bake-off stay as they were (they
    are still the most recent comparison there is); only the `chosen` flag
    moves, and the chosen row's label count and time say when the live model
    was last rebuilt and on how many votes. With no model to choose, the rows
    that exist are stamped anyway so the feed stops reading as needing a
    retrain for votes it has already been shown.

    `measured` carries error figures for the live model when the retrain had
    to work them out (see `_live_model_has_figures`); they fill the chosen
    row. Without them the row keeps whatever figures it already had.
    """
    with get_db_con() as cur:
        cur.execute(
            "UPDATE ranking_model_stats SET chosen = FALSE "
            "WHERE user_hash = %s AND feed_hash = %s AND chosen",
            (feed.user_hash, feed.name_hash),
        )
        if model_name is None:
            cur.execute(
                "UPDATE ranking_model_stats SET computed_at = NOW() "
                "WHERE user_hash = %s AND feed_hash = %s",
                (feed.user_hash, feed.name_hash),
            )
            return
        cur.execute(
            "INSERT INTO ranking_model_stats (user_hash, feed_hash, model_name, "
            "n_labels, mae, rmse, sign_accuracy, chosen, computed_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, TRUE, NOW()) "
            "ON CONFLICT (user_hash, feed_hash, model_name) DO UPDATE SET "
            "n_labels = EXCLUDED.n_labels, chosen = TRUE, "
            "mae = COALESCE(EXCLUDED.mae, ranking_model_stats.mae), "
            "rmse = COALESCE(EXCLUDED.rmse, ranking_model_stats.rmse), "
            "sign_accuracy = COALESCE(EXCLUDED.sign_accuracy, "
            "ranking_model_stats.sign_accuracy), "
            "computed_at = EXCLUDED.computed_at",
            (
                feed.user_hash,
                feed.name_hash,
                model_name,
                n_labels,
                measured.mae if measured else None,
                measured.rmse if measured else None,
                measured.sign_accuracy if measured else None,
            ),
        )


def _live_model_has_figures(feed: Feed, model_name: str) -> bool:
    """Whether the stats table already holds error figures for this model.

    A plain retrain only fits the live model, so a model that has never been
    through a bake-off (the feed just climbed a rung of the ladder, or a
    deploy added the model) would otherwise sit in the table as "in use" with
    blank figures until someone pressed "Retrain now".
    """
    with get_db_con() as cur:
        cur.execute(
            "SELECT 1 FROM ranking_model_stats "
            "WHERE user_hash = %s AND feed_hash = %s AND model_name = %s "
            "AND mae IS NOT NULL",
            (feed.user_hash, feed.name_hash, model_name),
        )
        return cur.fetchone() is not None


def _measure_live_model(
    labeled: List[ItemFeatures], winner: VoteModel
) -> Optional[ModelStats]:
    """Cross-validate the live model alone, the same way a bake-off does.

    A fresh instance is used so the folds never refit the model that is about
    to score the feed. One model costs a fraction of a full bake-off; the
    ladder's models are the quick ones.
    """
    try:
        measured = evaluate_models(labeled, models=[type(winner)()])
    except Exception as e:
        logging.exception(f"Measuring '{winner.name}' failed: {e}")
        return None
    return measured[0] if measured and measured[0].mae is not None else None


def load_model_stats(feed: Feed) -> List[dict]:
    with get_db_con() as cur:
        cur.execute(
            "SELECT model_name, n_labels, mae, rmse, sign_accuracy, chosen, "
            "computed_at FROM ranking_model_stats "
            "WHERE user_hash = %s AND feed_hash = %s ORDER BY mae ASC NULLS LAST",
            (feed.user_hash, feed.name_hash),
        )
        return cur.fetchall()


def training_summary(feed: Feed) -> dict:
    """When this feed's models were last trained, on how many votes, with
    which model — and how many votes have been cast since.

    A count above zero means the live predictions are behind the user's
    votes; the scheduled ranking job picks that up on its next pass, and the
    stats UI shows it so a retrain is an informed choice rather than a guess.
    """
    with get_db_con() as cur:
        cur.execute(
            # the label count comes from the newest row: a retrain without a
            # bake-off only rewrites the chosen model's row, and the older
            # rows still carry the count from the last comparison
            "SELECT MAX(computed_at) AS last_trained_at, "
            "(ARRAY_AGG(n_labels ORDER BY computed_at DESC, chosen DESC))[1] "
            "AS n_labels, "
            "MAX(model_name) FILTER (WHERE chosen) AS chosen_model "
            "FROM ranking_model_stats WHERE user_hash = %s AND feed_hash = %s",
            (feed.user_hash, feed.name_hash),
        )
        row = cur.fetchone() or {}
        last_trained_at = row.get("last_trained_at")
        # Shared votes again: a vote cast on this item in another feed trains
        # this one too, so it counts as new here as well.
        cur.execute(
            "SELECT COUNT(*) AS n FROM feed_items c "
            "JOIN user_item_votes v ON v.user_hash = c.user_hash "
            " AND v.item_url_hash = c.item_url_hash "
            "WHERE c.user_hash = %s AND c.feed_hash = %s "
            "AND (%s::timestamptz IS NULL OR v.score_date > %s::timestamptz)",
            (feed.user_hash, feed.name_hash, last_trained_at, last_trained_at),
        )
        votes_since = cur.fetchone()["n"]
    return {
        "last_trained_at": last_trained_at,
        "trained_model": row.get("chosen_model"),
        "trained_labels": row.get("n_labels") or 0,
        "votes_since_training": votes_since,
    }


# Rows written per statement when the feed's predictions are saved. One
# UPDATE per article meant a round trip per article — thousands of them, and
# the database is a separate container, so the trips were most of the cost.
PREDICTION_WRITE_BATCH = 500


def _write_predictions(
    feed: Feed, items: List[ItemFeatures], scores, confs, model_name: str
) -> None:
    """Save the winner's score for every article, in batches.

    `execute_values` takes exactly one placeholder for its rows, so the
    constants ride along in each row rather than as separate parameters —
    a few repeated bytes per row against a round trip per row, which on a
    feed of thousands of articles is the whole difference.
    """
    rows = [
        (
            item.url_hash,
            float(score),
            float(conf),
            model_name,
            feed.user_hash,
            feed.name_hash,
        )
        for item, score, conf in zip(items, scores, confs)
    ]
    if not rows:
        return
    with get_db_con() as cur:
        execute_values(
            cur,
            "UPDATE feed_items SET predicted_score = v.score, "
            "predicted_confidence = v.confidence, predicted_model = v.model, "
            "predicted_at = NOW() FROM (VALUES %s) AS v"
            " (item_url_hash, score, confidence, model, user_hash, feed_hash) "
            "WHERE feed_items.user_hash = v.user_hash "
            "AND feed_items.feed_hash = v.feed_hash "
            "AND feed_items.item_url_hash = v.item_url_hash",
            rows,
            template="(%s, %s::double precision, %s::double precision, %s, %s, %s)",
            page_size=PREDICTION_WRITE_BATCH,
        )


def training_steps(bakeoff: bool = False) -> int:
    """Steps a training run reports: reading the votes, fitting the live
    model, then scoring the feed with it. A bake-off adds one step per model
    cross-validated in between."""
    return 3 + (len(all_models()) if bakeoff else 0)


def _evaluation_step(model_index: int) -> int:
    """Reading the votes is step 0, so model `i` is step `i + 1`."""
    return model_index + 1


def _fit_live_model(labeled: List[ItemFeatures]) -> Optional[VoteModel]:
    """Fit the model the live rule names for this many votes.

    Walks `LIVE_MODEL_LADDER` from the rule's pick downwards, so a model that
    cannot be fit on these particular votes hands over to the next rung
    instead of leaving the feed unranked.
    """
    by_name = {m.name: m for m in all_models()}
    for name in LIVE_MODEL_LADDER:
        model = by_name[name]
        if len(labeled) < max(model.min_labels, 2):
            continue
        try:
            model.fit(labeled)
        except Exception as e:
            logging.exception(f"Fitting '{name}' failed, trying the next: {e}")
            continue
        return model
    return None


def rank_feed(feed: Feed, bakeoff: bool = False) -> List[ModelStats]:
    """Fit the live model on this feed's votes and predict a vote for every
    item with it. Returns the stats rows it saved.

    Which model that is comes from a fixed rule on the number of votes (see
    `ranking.models.live_model_name`), so an ordinary retrain is a single fit.
    With `bakeoff`, every model is cross-validated first and the per-model
    error figures are saved for the stats screen; the comparison is reported,
    it does not pick the model.

    The feed's articles are only read once there is a model to score them
    with: fitting learns from the labeled rows alone, which is a few dozen
    out of thousands.

    Progress is reported to `ranking.progress` as it goes; that is a no-op
    unless a run was registered for this feed (see `train_feed`), so calling
    this directly stays a plain synchronous operation.
    """
    report = _reporter(feed)

    # the phase label already says what this is; a note would only repeat it
    report(progress.PHASE_LOADING, 0)
    labeled = load_feed_features(feed, labeled_only=True)
    labeled = [f for f in labeled if f.label is not None]

    def on_progress(index, count, model_name, folds_done, fold_count):
        # A fold-level fraction keeps the bar moving inside one model: the
        # tree models take tens of seconds to cross-validate on their own.
        fraction = folds_done / fold_count if fold_count else 0.0
        report(
            progress.PHASE_EVALUATING,
            _evaluation_step(index) + fraction,
            model_name=model_name,
            # only the fold count adds anything here: the phase names the
            # work and model_name names the model
            note=f"fold {folds_done} of {fold_count}" if fold_count > 1 else None,
        )

    stats: List[ModelStats] = []
    if bakeoff:
        stats = evaluate_models(labeled, on_progress=on_progress)
    train_step = _evaluation_step(len(all_models())) if bakeoff else 1

    winner = None
    if len(labeled) >= MIN_LABELS_TO_RANK:
        report(
            progress.PHASE_TRAINING,
            train_step,
            note=f"on all {len(labeled)} votes",
        )
        winner = _fit_live_model(labeled)
    winner_name = winner.name if winner is not None else None

    if bakeoff:
        # the bake-off marks its lowest-error model; the live rule overrides it
        for s in stats:
            s.chosen = s.model_name == winner_name
        save_model_stats(feed, stats)
    else:
        measured = None
        if winner is not None and not _live_model_has_figures(feed, winner_name):
            report(
                progress.PHASE_TRAINING,
                train_step + 0.5,
                model_name=winner_name,
                note="measuring its error on your votes",
            )
            measured = _measure_live_model(labeled, winner)
        save_live_choice(feed, winner_name, len(labeled), measured)
        if winner_name is not None:
            stats = [
                ModelStats(
                    model_name=winner_name,
                    n_labels=len(labeled),
                    mae=measured.mae if measured else None,
                    rmse=measured.rmse if measured else None,
                    sign_accuracy=measured.sign_accuracy if measured else None,
                    chosen=True,
                )
            ]

    if winner is None:
        return stats

    # Only now is the whole feed worth reading: the winner scores every
    # article, the labeled ones included, so the "include voted" view still
    # sorts sensibly.
    predict_step = train_step + 1
    report(
        progress.PHASE_PREDICTING,
        predict_step,
        model_name=winner_name,
        note="reading the feed's articles",
    )
    features = load_feed_features(feed)
    for f in features:
        f.label_date = None  # predict ages as-of now

    report(
        progress.PHASE_PREDICTING,
        predict_step,
        model_name=winner_name,
        note=f"scoring {len(features)} articles",
    )
    scores, confs = winner.predict(features)

    report(
        progress.PHASE_PREDICTING,
        predict_step + 0.5,
        model_name=winner_name,
        note=f"saving {len(features)} predictions",
    )
    _write_predictions(feed, features, scores, confs, winner_name)
    logging.info(
        f"Ranked feed {feed.name} with model '{winner_name}' "
        f"({len(labeled)} labels, {len(features)} items)"
    )
    return stats


def chosen_model_name(feed: Feed) -> Optional[str]:
    """The model the last retrain ranked this feed with, if any."""
    with get_db_con() as cur:
        cur.execute(
            "SELECT model_name FROM ranking_model_stats "
            "WHERE user_hash = %s AND feed_hash = %s AND chosen",
            (feed.user_hash, feed.name_hash),
        )
        row = cur.fetchone()
    return row["model_name"] if row else None


def score_feed(feed: Feed) -> int:
    """Predict for this feed's unscored items using the already-chosen model.

    Returns the number of items scored. No stats write and nothing but the
    new rows read: the model the last retrain used is re-fit on the current
    labels and applied to the articles that have never been scored. A feed
    whose votes have not changed does not need its whole ranking rewritten,
    only a score for the articles that have just arrived.

    The re-fit is needed because fitted models are not persisted anywhere;
    storing the winner would remove even that, at the cost of having model
    files to version.

    A feed whose chosen model no longer exists (a deploy dropped it) is handed
    to a full training run instead, since only that can choose a new one, and
    reports 0 scored here.
    """
    winner_name = chosen_model_name(feed)
    if winner_name is None:
        return 0  # nothing has been chosen yet; only a full run can choose

    winner = next((m for m in all_models() if m.name == winner_name), None)
    if winner is None:
        logging.info(
            f"Feed {feed.name} was scored by model '{winner_name}', which this "
            "build no longer has; retraining to pick a new one"
        )
        train_feed(feed)
        return 0

    labeled = load_feed_features(feed, labeled_only=True)
    labeled = [f for f in labeled if f.label is not None]
    if len(labeled) < MIN_LABELS_TO_RANK:
        return 0

    features = load_feed_features(feed, unscored_only=True)
    if not features:
        return 0
    for f in features:
        f.label_date = None  # predict ages as-of now

    with task_run(KIND_FEED_SCORING, feed.user_hash, feed.name) as run:
        winner.fit(labeled)
        scores, confs = winner.predict(features)
        _write_predictions(feed, features, scores, confs, winner_name)
        run.detail = (
            f"{len(features)} new article(s) scored by '{winner_name}' "
            f"({len(labeled)} labels)"
        )
    logging.info(
        f"Scored {len(features)} new article(s) in feed {feed.name} with the "
        f"already-chosen model '{winner_name}' ({len(labeled)} labels)"
    )
    return len(features)


def _reporter(feed: Feed):
    """A progress callback bound to this feed."""

    def report(phase, step, model_name=None, note=None):
        progress.update(
            feed.user_hash,
            feed.name_hash,
            step=step,
            phase=phase,
            model_name=model_name,
            note=note,
        )

    return report


def start_training(feed: Feed, bakeoff: bool = False) -> bool:
    """Claim this feed for a training run, so the UI can show it as running
    the moment it is asked for. False when one is already in flight — a second
    click, or the scheduler reaching a feed the user just asked to retrain.

    The caller must then call `run_training`, on this thread or another.
    """
    return progress.start(feed.user_hash, feed.name_hash, training_steps(bakeoff))


def run_training(feed: Feed, bakeoff: bool = False) -> List[ModelStats]:
    """Do the training claimed by `start_training`, reporting its progress.

    `ranking.progress` drives the live progress bar and forgets the run once
    the UI has collected it; the task run outlives the process, which is what
    the tasks page reads to show how long training actually takes.
    """
    with task_run(KIND_FEED_TRAINING, feed.user_hash, feed.name) as run:
        try:
            stats = rank_feed(feed, bakeoff=bakeoff)
        except Exception as e:
            progress.finish(feed.user_hash, feed.name_hash, error=str(e))
            raise
        progress.finish(feed.user_hash, feed.name_hash)
        chosen = next((s.model_name for s in stats if s.chosen), None)
        labels = max((s.n_labels for s in stats), default=0)
        if bakeoff:
            run.detail = f"{len(stats)} model(s) cross-validated on {labels} label(s)"
            run.detail += f", ranked by '{chosen}'" if chosen else ", none eligible yet"
        elif chosen:
            run.detail = f"'{chosen}' trained on {labels} label(s)"
        else:
            run.detail = "not enough votes to rank yet"
    return stats


def train_feed(feed: Feed, bakeoff: bool = False) -> Optional[List[ModelStats]]:
    """`rank_feed` with progress tracking, for anything the UI can watch.
    Returns None when a run for this feed is already in flight."""
    if not start_training(feed, bakeoff):
        return None
    return run_training(feed, bakeoff)


# Every label this feed learns from, as a timestamp: the newest vote cast on
# one of its items (in any feed — votes are shared, see user_item_votes) and
# the newest time one of its items was added to a list, which counts as a vote
# of its own. 'epoch' stands in for "no labels at all", so the comparison
# against the last training run stays a plain one.
_NEWEST_LABEL_SQL = (
    " GREATEST("
    "  COALESCE((SELECT MAX(v.score_date) FROM feed_items c"
    "   JOIN user_item_votes v ON v.user_hash = c.user_hash"
    "    AND v.item_url_hash = c.item_url_hash"
    "   WHERE c.user_hash = f.user_hash AND c.feed_hash = f.name_hash),"
    "   'epoch'),"
    "  COALESCE((SELECT MAX(li.added_at) FROM feed_items c"
    "   JOIN list_items li ON li.user_hash = c.user_hash"
    "    AND li.item_url_hash = c.item_url_hash"
    "   WHERE c.user_hash = f.user_hash AND c.feed_hash = f.name_hash),"
    "   'epoch')"
    " )"
)

# When this feed's models were last built. NULL means never.
_LAST_TRAINED_SQL = (
    " (SELECT MAX(s.computed_at) FROM ranking_model_stats s"
    "  WHERE s.user_hash = f.user_hash AND s.feed_hash = f.name_hash)"
)

# How many of this feed's items carry a label. Mirrors _LABELED_ONLY_SQL, so
# the count matches what a training run would actually read.
_LABEL_COUNT_SQL = (
    " (SELECT COUNT(*) FROM feed_items c"
    "  WHERE c.user_hash = f.user_hash AND c.feed_hash = f.name_hash"
    "   AND (EXISTS (SELECT 1 FROM user_item_votes v"
    "     WHERE v.user_hash = c.user_hash"
    "      AND v.item_url_hash = c.item_url_hash)"
    "    OR EXISTS (SELECT 1 FROM list_items li"
    "     WHERE li.user_hash = c.user_hash"
    "      AND li.item_url_hash = c.item_url_hash)))"
)


# Whether the feed is ranked by a model the live rule never picks: one chosen
# by the old lowest-error bake-off before the rule existed. Such a feed is
# retrained once, which moves it onto the ladder.
_OFF_LADDER_SQL = (
    " EXISTS (SELECT 1 FROM ranking_model_stats s"
    "  WHERE s.user_hash = f.user_hash AND s.feed_hash = f.name_hash"
    "   AND s.chosen AND s.model_name <> ALL(%s))"
)


def feeds_needing_training() -> List[Feed]:
    """Feeds whose newest label is newer than their newest model stats, plus
    feeds that have never been trained but now have labels, plus feeds still
    ranked by a model the live rule does not use.

    This is the gate that stops a retrain from running for nothing. Ingesting
    an article used to make a feed eligible for one, to learn from exactly the
    votes it had already learned from. A new article is not new evidence;
    only a vote (or a list add, which counts as one) is.

    Votes are shared: a label counts if the user voted on an item *in this
    feed* from any feed (via user_item_votes), so voting in one feed schedules
    every feed the item appears in for retraining.

    A feed that has never been trained waits until it has
    MIN_LABELS_TO_RANK labels, since below that there is nothing a model can
    be fit on anyway.
    """
    with get_db_con() as cur:
        cur.execute(
            "SELECT f.user_hash, f.name FROM feeds f WHERE"
            f" ({_NEWEST_LABEL_SQL} > COALESCE({_LAST_TRAINED_SQL}, 'epoch')"
            f"  AND ({_LAST_TRAINED_SQL} IS NOT NULL"
            f"   OR {_LABEL_COUNT_SQL} >= %s))"
            f" OR {_OFF_LADDER_SQL}",
            (MIN_LABELS_TO_RANK, list(LIVE_MODEL_LADDER)),
        )
        rows = cur.fetchall()
    return [Feed(user_hash=row["user_hash"], name=row["name"]) for row in rows]


def feeds_needing_scoring() -> List[Feed]:
    """Feeds with a chosen model and at least one unscored item.

    These are the feeds that just ingested something. Their model is current;
    only the new articles are unknown to it, and `score_feed` is what tells
    them apart from a feed whose votes actually moved.
    """
    with get_db_con() as cur:
        cur.execute(
            "SELECT f.user_hash, f.name FROM feeds f WHERE"
            " EXISTS (SELECT 1 FROM ranking_model_stats s"
            "  WHERE s.user_hash = f.user_hash AND s.feed_hash = f.name_hash"
            "   AND s.chosen)"
            " AND EXISTS (SELECT 1 FROM feed_items c"
            "  WHERE c.user_hash = f.user_hash AND c.feed_hash = f.name_hash"
            "   AND c.predicted_at IS NULL)"
        )
        rows = cur.fetchall()
    return [Feed(user_hash=row["user_hash"], name=row["name"]) for row in rows]


def feed_ranking_job() -> None:
    """Retrain feeds whose votes changed; score new articles everywhere else.

    Training goes through `train_feed` so a scheduled retrain shows up in the
    UI's training progress exactly like one the user asked for. A score-only
    pass deliberately does not register there: the training indicator then
    means "the model is being rebuilt", which is now a real distinction, and
    `training_summary` already reports whether the model is behind the votes.
    """
    trained = set()
    for feed in feeds_needing_training():
        try:
            train_feed(feed)
            trained.add((feed.user_hash, feed.name_hash))
        except Exception as e:
            logging.exception(f"Ranking feed {feed.name} failed: {e}")

    for feed in feeds_needing_scoring():
        if (feed.user_hash, feed.name_hash) in trained:
            continue  # a full run already scored every article
        try:
            score_feed(feed)
        except Exception as e:
            logging.exception(f"Scoring feed {feed.name} failed: {e}")


def label_counts(feed: Feed) -> dict:
    with get_db_con() as cur:
        # Shared votes: count each item in this feed the user has voted on in
        # any feed (one row per item via user_item_votes).
        cur.execute(
            "SELECT COUNT(*) FILTER (WHERE v.score > 0) AS up, "
            "COUNT(*) FILTER (WHERE v.score < 0) AS down, "
            "COUNT(*) FILTER (WHERE v.score = 0) AS neutral "
            "FROM feed_items c "
            "JOIN user_item_votes v ON v.user_hash = c.user_hash "
            " AND v.item_url_hash = c.item_url_hash "
            "WHERE c.user_hash = %s AND c.feed_hash = %s",
            (feed.user_hash, feed.name_hash),
        )
        counts = cur.fetchone()
        cur.execute(
            "SELECT COUNT(*) AS total, "
            "COUNT(*) FILTER (WHERE predicted_score IS NOT NULL) AS predicted "
            "FROM feed_items WHERE user_hash = %s AND feed_hash = %s",
            (feed.user_hash, feed.name_hash),
        )
        items = cur.fetchone()
    return {
        "up": counts["up"],
        "down": counts["down"],
        "neutral": counts["neutral"],
        "total_items": items["total"],
        "predicted_items": items["predicted"],
    }
