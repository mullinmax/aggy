import os
import threading
import warnings

# Guard against the musl/OpenBLAS segfault on alpine: BLAS must not spawn
# its own worker threads (they get musl's 128KB stack and crash on big
# matrices), and Python-created worker threads (uvicorn's threadpool,
# APScheduler) need a roomier stack for numpy. Both must be set before
# numpy is first imported / any thread is started.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
threading.stack_size(4 * 1024 * 1024)

from pathlib import Path
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from apscheduler.schedulers.asyncio import AsyncIOScheduler
import logging
from contextlib import asynccontextmanager
import uvicorn
from datetime import datetime, timedelta

BASE_DIR = Path(__file__).resolve().parent

from config import config
from routers.admin import admin_router
from routers.auth import auth_router
from routers.extension import extension_router
from routers.feed import feed_router
from routers.source_template import source_template_router
from routers.source import source_router
from routers.source_analyze import source_analyze_router
from routers.bulk_import import bulk_import_router
from routers.item import item_router
from routers.list import list_router
from routers.stats import stats_router
from routers.task import task_router
from routers.experiment import experiment_router
from routers.web import web_router
from routers.suggestion import suggestion_router
from bridge.jobs import rss_bridge_get_templates_job
from bridge.rsshub import rsshub_get_templates_job
from builtin_templates import create_builtin_source_templates
from ingest.jobs import (
    source_ingestion_scheduling_job,
    source_ingestion_job,
    download_embedding_model_job,
    backfill_image_embeddings_job,
    prune_ingest_attempts_job,
)
from ranking.engine import feed_ranking_job
from ranking.experiments.embeddings import backfill_experiment_embeddings_job
from ranking.experiments.runner import experiment_job, requeue_interrupted
from neighbors.graph import neighbor_graph_job
from dedup.fingerprint_job import fingerprint_images_job
from discovery.mentions import extract_mentions_job
from discovery.related import related_signals_job
from discovery.suggest import source_suggestions_job
from db.task_run import abandon_running_runs

# Scheduler instance
scheduler = AsyncIOScheduler()

# HS256 wants a key at least as long as its 32-byte digest; PyJWT warns about
# a shorter one on every single encode and decode, which in practice means a
# multi-line warning per authenticated request. Say it once, loudly, at start
# up instead -- the operator fixes this by setting a longer JWT_SECRET, and
# repeating it on every request only hides the rest of the log.
_MIN_JWT_SECRET_BYTES = 32


def check_jwt_secret() -> None:
    """Fail fast on a missing JWT_SECRET, warn once on a too-short one."""
    from jwt.warnings import InsecureKeyLengthWarning

    secret = config.get("JWT_SECRET")

    if len(str(secret).encode()) < _MIN_JWT_SECRET_BYTES:
        logging.warning(
            f"JWT_SECRET is shorter than {_MIN_JWT_SECRET_BYTES} bytes, which "
            "is below the minimum recommended for "
            f"{config.get('JWT_ALGORITHM')}. Set a longer secret (e.g. "
            "`openssl rand -hex 32`); doing so signs users out once."
        )
        warnings.filterwarnings("ignore", category=InsecureKeyLengthWarning)


@asynccontextmanager
async def app_lifespan(app: FastAPI):
    logging.info("API starting up...")

    # Fail fast on missing critical config instead of erroring on first login.
    check_jwt_secret()

    try:
        create_builtin_source_templates()
    except Exception as e:
        logging.error(f"Failed to seed builtin source templates: {e}")

    # A task run still marked running belongs to a process that is gone, and
    # nothing will ever finish it. Left alone it would show the tasks page a
    # pass that has apparently been going since before the restart.
    abandon_running_runs()
    # An experiment a restart cut short goes back in the queue instead: asking
    # for one is fire-and-forget, and a deploy should not lose it.
    requeue_interrupted()

    scheduler.add_job(
        func=source_ingestion_scheduling_job,
        trigger="interval",
        seconds=60 * config.get_int("SOURCE_READ_INTERVAL_MINUTES"),
        id="source_ingestion_scheduling_job",
        replace_existing=False,
        next_run_time=datetime.now(),
    )

    # add scheduler job for ingesting sources every n seconds. Several may run
    # at once: a video listing or a headless render takes far longer than the
    # interval, and with a single instance one slow source stalls the queue.
    scheduler.add_job(
        func=source_ingestion_job,
        trigger="interval",
        seconds=config.get_int("SOURCE_INGESTION_RUN_INTERVAL_SECONDS"),
        id="source_ingestion_job",
        replace_existing=False,
        max_instances=config.get_int("SOURCE_INGESTION_MAX_CONCURRENCY"),
        next_run_time=datetime.now(),
    )

    # add scheduler job for parsing the rss bridge templates every 12 hours
    scheduler.add_job(
        func=rss_bridge_get_templates_job,
        trigger="interval",
        seconds=60 * 60 * 12,
        id="rss_bridge_get_templates_job",
        replace_existing=False,
        next_run_time=datetime.now(),
    )

    # and the same for the RSSHub route catalog, when that service is running
    scheduler.add_job(
        func=rsshub_get_templates_job,
        trigger="interval",
        seconds=60 * 60 * 12,
        id="rsshub_get_templates_job",
        replace_existing=False,
        next_run_time=datetime.now(),
    )

    # re-rank feeds whose votes/items changed since the last prediction pass
    scheduler.add_job(
        func=feed_ranking_job,
        trigger="interval",
        seconds=60 * config.get_int("RANKING_INTERVAL_MINUTES"),
        id="feed_ranking_job",
        replace_existing=False,
        next_run_time=datetime.now(),
    )

    # add scheduler job for downloading the embedding model once at start up
    scheduler.add_job(
        func=download_embedding_model_job,
        trigger="date",
        run_date=datetime.now(),
        id="download_embedding_model_job",
        replace_existing=False,
    )

    # embed preview images that have no embedding yet — items scraped before the
    # image service existed, and items whose image download failed earlier. Runs
    # at start up and then on an interval, since a failed fetch is worth
    # retrying (no-op when the service isn't configured). A pass held up by slow
    # image hosts can outlast the interval; the job keeps its own attempt state
    # in the database, so skipping the overlapping run and coalescing the
    # missed ones into one is exactly right — nothing is lost.
    scheduler.add_job(
        func=backfill_image_embeddings_job,
        trigger="interval",
        seconds=60 * config.get_int("IMAGE_EMBED_BACKFILL_INTERVAL_MINUTES"),
        id="backfill_image_embeddings_job",
        replace_existing=False,
        next_run_time=datetime.now(),
        max_instances=1,
        coalesce=True,
    )

    # Embed voted articles with the candidate models the prediction
    # experiments compare (round 4). Stored apart from the live vectors, so
    # the recommender never reads them; a no-op once every vote is covered.
    scheduler.add_job(
        func=backfill_experiment_embeddings_job,
        trigger="interval",
        seconds=60 * config.get_int("EXPERIMENT_EMBED_INTERVAL_MINUTES"),
        id="backfill_experiment_embeddings_job",
        replace_existing=False,
        next_run_time=datetime.now() + timedelta(minutes=5),
        max_instances=1,
        coalesce=True,
    )

    # Fingerprint recent articles' pictures, so the same picture posted to two
    # places is caught as a duplicate even though the two files differ. Runs
    # at start up so an existing install fingerprints its recent articles
    # straight away; like the backfill above, its progress lives on the rows.
    scheduler.add_job(
        func=fingerprint_images_job,
        trigger="interval",
        seconds=60 * config.get_int("IMAGE_FINGERPRINT_INTERVAL_MINUTES"),
        id="fingerprint_images_job",
        replace_existing=False,
        next_run_time=datetime.now(),
        max_instances=1,
        coalesce=True,
    )

    # Read new articles for what they link to (subreddits, channels, sites),
    # the raw material for suggesting sources. Parsing only, no requests; on
    # first start it works through the backlog a batch at a time.
    scheduler.add_job(
        func=extract_mentions_job,
        trigger="interval",
        seconds=120,
        id="extract_mentions_job",
        replace_existing=False,
        next_run_time=datetime.now(),
        max_instances=1,
        coalesce=True,
    )

    # For upvoted articles only: ask reddit where else the link was posted
    # and YouTube what it shows next to the video. A handful of requests per
    # run, through the same rate limits as ingestion.
    scheduler.add_job(
        func=related_signals_job,
        trigger="interval",
        minutes=10,
        id="related_signals_job",
        replace_existing=False,
        next_run_time=datetime.now() + timedelta(minutes=5),
        max_instances=1,
        coalesce=True,
    )

    # Suggest new sources for each feed, once a day: each pass fetches a few
    # candidate sites per feed, so it runs rarely and one account at a time.
    scheduler.add_job(
        func=source_suggestions_job,
        trigger="interval",
        hours=24,
        id="source_suggestions_job",
        replace_existing=False,
        next_run_time=datetime.now() + timedelta(minutes=30),
        max_instances=1,
        coalesce=True,
    )

    # Link each article to the ones most like it, then group the ones that
    # turn out to be the same story. One pass, because the duplicate check is a
    # reading of the graph the same pass just built -- and the links it leaves
    # behind are also what the recommender reads a neighbour's votes from and
    # what the reader shows beside an article. Runs at start up too, so an
    # existing install starts working through its backlog straight away rather
    # than after the first interval; an article with no links yet reads as
    # having no neighbours and no duplicates, so the feed keeps working
    # throughout. Progress lives on the rows themselves, so an overrun pass is
    # skipped and coalesced rather than stacked.
    scheduler.add_job(
        func=neighbor_graph_job,
        trigger="interval",
        seconds=60 * config.get_int("NEIGHBOR_GRAPH_INTERVAL_MINUTES"),
        id="neighbor_graph_job",
        replace_existing=False,
        next_run_time=datetime.now(),
        max_instances=1,
        coalesce=True,
    )

    # Trim the ingest attempt history that backs the source-reliability stats.
    # Runs at start up too, so a deployment that was down long enough for the
    # window to lapse doesn't carry the backlog until the first interval.
    scheduler.add_job(
        func=prune_ingest_attempts_job,
        trigger="interval",
        seconds=60 * config.get_int("ATTEMPT_PRUNE_INTERVAL_MINUTES"),
        id="prune_ingest_attempts_job",
        replace_existing=False,
        next_run_time=datetime.now(),
        max_instances=1,
        coalesce=True,
    )

    # Work the queue of prediction experiments, one at a time. The job does
    # nothing when the queue is empty, so the short interval only decides how
    # soon a newly asked-for experiment starts; a run that outlasts it is
    # skipped over rather than doubled up.
    scheduler.add_job(
        func=experiment_job,
        trigger="interval",
        seconds=20,
        id="prediction_experiment_job",
        replace_existing=False,
        next_run_time=datetime.now(),
        max_instances=1,
        coalesce=True,
    )

    scheduler.start()

    yield

    logging.info("API shutting down...")
    scheduler.shutdown(wait=False)


# create app with lifespan context manager
app = FastAPI(lifespan=app_lifespan, version=config.get("BUILD_VERSION"))

# The browser extension calls this API from its own origin
# (chrome-extension://<id>), which makes every one of its requests cross-origin.
# Only extension origins are allowed by default -- a web page on some other
# site still cannot read a user's feeds -- and EXTRA_CORS_ORIGINS lets an
# operator add their own (a Firefox moz-extension origin, a separate frontend).
extra_origins = [
    origin.strip()
    for origin in config.get("EXTRA_CORS_ORIGINS", "").split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=extra_origins,
    allow_origin_regex=r"^(chrome|moz)-extension://[A-Za-z0-9\-]+$",
    allow_methods=["*"],
    allow_headers=["*"],
)

# static files
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

# routers
app.include_router(admin_router, tags=["Admin"])
app.include_router(auth_router, prefix="/auth", tags=["Authentication"])
app.include_router(feed_router, prefix="/feed", tags=["Feeds"])
app.include_router(
    source_template_router, prefix="/source_template", tags=["Source Templates"]
)
app.include_router(source_router, prefix="/source", tags=["Sources"])
app.include_router(
    suggestion_router, prefix="/suggestion", tags=["Source Suggestions"]
)
app.include_router(
    source_analyze_router, prefix="/source_analyze", tags=["Source Analysis"]
)
app.include_router(bulk_import_router, prefix="/import", tags=["Bulk Import"])
app.include_router(item_router, prefix="/item", tags=["Items"])
app.include_router(extension_router, prefix="/extension", tags=["Browser Extension"])
app.include_router(list_router, prefix="/list", tags=["Lists"])
app.include_router(stats_router, prefix="/stats", tags=["Stats"])
app.include_router(task_router, prefix="/tasks", tags=["Background Tasks"])
app.include_router(
    experiment_router, prefix="/experiments", tags=["Prediction Experiments"]
)
app.include_router(web_router)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

    # APScheduler narrates every job it starts and finishes. The ingest queue
    # runs every fifteen seconds, so that is four lines a minute saying only
    # that the scheduler is working -- and the jobs already log what they
    # actually did. Keep its warnings (a job overrunning its interval, a
    # missed run), drop the running commentary.
    logging.getLogger("apscheduler.executors").setLevel(logging.WARNING)
    logging.getLogger("apscheduler.scheduler").setLevel(logging.WARNING)
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=8000,
        log_level="info",
        proxy_headers=True,
        forwarded_allow_ips="*",
    )
