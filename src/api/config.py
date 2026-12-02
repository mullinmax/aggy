import os

KNOWN_CONFIG_VALUES = [
    "SOURCE_READ_INTERVAL_MINUTES",
    "SOURCE_INGESTION_RUN_INTERVAL_SECONDS",
    # How many sources may be ingested at once. One slow source (a video
    # listing walking result pages, a headless render) otherwise holds up
    # every other source's turn.
    "SOURCE_INGESTION_MAX_CONCURRENCY",
    "PYTEST_RUNTIME_TYPE",
    "JWT_ALGORITHM",
    "JWT_SECRET",
    "DB_HOST",
    "DB_PORT",
    "DB_USER",
    "DB_PASSWORD",
    "DB_NAME",
    "EXTRACT_HOST",
    "EXTRACT_PORT",
    "OLLAMA_HOST",
    "OLLAMA_PORT",
    "OLLAMA_USER",
    "OLLAMA_PASSWORD",
    "OLLAMA_EMBEDDING_MODEL",
    "OLLAMA_EMBEDDING_NUM_CTX",
    # Image (thumbnail) embeddings are produced by a dedicated CLIP service
    # (src/image_embed), since Ollama can't embed images.
    "IMAGE_EMBED_HOST",
    "IMAGE_EMBED_PORT",
    "IMAGE_EMBED_MODEL",
    "IMAGE_EMBED_TIMEOUT_SECONDS",
    "IMAGE_EMBED_BACKFILL_INTERVAL_MINUTES",
    "IMAGE_EMBED_BACKFILL_BATCH_SIZE",
    "IMAGE_EMBED_BACKFILL_CONCURRENCY",
    "IMAGE_EMBED_MAX_ATTEMPTS",
    "IMAGE_EMBED_RETRY_MINUTES",
    "IMAGE_EMBED_MAX_RETRY_MINUTES",
    "IMAGE_FETCH_USER_AGENT",
    # Candidate embedding models the prediction experiments compare against
    # the live ones (ranking/experiments/embeddings.py). Comma separated.
    "EXPERIMENT_TEXT_EMBEDDING_MODELS",
    "EXPERIMENT_IMAGE_EMBEDDING_MODELS",
    "EXPERIMENT_EMBED_INTERVAL_MINUTES",
    "EXPERIMENT_EMBED_BATCH_SIZE",
    "EXPERIMENT_EMBED_MAX_ATTEMPTS",
    "OLLAMA_ANALYSIS_MODEL",
    "OLLAMA_ANALYSIS_NUM_CTX",
    "RSS_BRIDGE_HOST",
    "RSS_BRIDGE_PORT",
    # Second bridge: RSSHub covers a different (much larger) set of sites than
    # rss-bridge. Optional; unset means its templates simply aren't offered.
    "RSSHUB_HOST",
    "RSSHUB_PORT",
    # Redlib, which reads reddit with a session cookie and serves it as RSS.
    # Reddit ended its own RSS feeds on 13 Nov 2026, so without this reddit
    # sources can't be read. Optional; unset means reddit is fetched directly.
    "REDLIB_HOST",
    "REDLIB_PORT",
    # Metadata-only video-site extraction (src/ytdlp). Optional; unset means
    # "ytdlp" sources can't be created or ingested.
    "YTDLP_HOST",
    "YTDLP_PORT",
    # Headless browser used to render pages before scraping them (src/render).
    # Optional; unset falls back to a plain HTTP fetch everywhere.
    "RENDER_HOST",
    "RENDER_PORT",
    "BUILD_VERSION",
    "JWT_EXPIRATION_DAYS",
    "SIGNUP_ENABLED",
    "RANKING_INTERVAL_MINUTES",
    # Reddit is rate-limited far more aggressively than most feeds, so it gets
    # its own (slower) default check frequency and a global adaptive throttle.
    "REDDIT_SOURCE_READ_INTERVAL_MINUTES",
    "REDDIT_MIN_REQUEST_INTERVAL_SECONDS",
    "REDDIT_MAX_REQUEST_INTERVAL_SECONDS",
    "REDDIT_INITIAL_REQUEST_INTERVAL_SECONDS",
    "REDDIT_BLOCK_THRESHOLD",
    "REDDIT_BLOCK_COOLDOWN_SECONDS",
    "REDDIT_MAX_BLOCK_COOLDOWN_SECONDS",
    # Seconds between the YouTube lookups made for upvoted articles when
    # suggesting sources (discovery.related).
    "DISCOVERY_YOUTUBE_REQUEST_INTERVAL_SECONDS",
    # Per-site circuit breaker over all source ingests, and how long the
    # attempt history behind the reliability stats is kept.
    "HOST_FAILURE_THRESHOLD",
    "HOST_COOLDOWN_SECONDS",
    "HOST_MAX_COOLDOWN_SECONDS",
    "SOURCE_ATTEMPT_HISTORY_DAYS",
    "ATTEMPT_PRUNE_INTERVAL_MINUTES",
    # Comma-separated extra origins allowed to call the API cross-origin.
    # Browser-extension origins are always allowed; this is for anything else.
    "EXTRA_CORS_ORIGINS",
    # Near-duplicate article detection (src/api/dedup). Every threshold is
    # config so it can be tuned against a real corpus without a code change.
    # It has no interval or batch size of its own: examining an article is the
    # second half of the similarity pass below, and shares its budget.
    "DUPLICATE_WINDOW_DAYS",
    "DUPLICATE_MAX_GROUP",
    "DUPLICATE_RECHECK_DAYS",
    "DUPLICATE_SIMILARITY_THRESHOLD",
    "DUPLICATE_CANDIDATE_FLOOR",
    "DUPLICATE_MODEL_MIN_LABELS",
    "DUPLICATE_MODEL_DECISION",
    # The picture signal: the same image posted twice (see dedup/fingerprint.py)
    "DUPLICATE_IMAGE_MAX_DISTANCE",
    "DUPLICATE_IMAGE_MIN_SIDE",
    "DUPLICATE_IMAGE_MAX_SHARED",
    # The pass that fingerprints recent articles' pictures for that signal.
    "IMAGE_FINGERPRINT_INTERVAL_MINUTES",
    "IMAGE_FINGERPRINT_BATCH_SIZE",
    "IMAGE_FINGERPRINT_CONCURRENCY",
    "IMAGE_FINGERPRINT_DAYS",
    "IMAGE_FINGERPRINT_MAX_ATTEMPTS",
    # How far back "mark as duplicate" looks for the article you saw before.
    "DUPLICATE_PICKER_DAYS",
    # The similarity pass (src/api/neighbors): the nearest-neighbour graph over
    # each feed, which the embedding duplicate signal, the recommender and the
    # reader's related-articles rail are all read out of.
    "NEIGHBOR_GRAPH_INTERVAL_MINUTES",
    "NEIGHBOR_GRAPH_TIME_BUDGET_SECONDS",
    "NEIGHBOR_GRAPH_BATCH_SIZE",
    "NEIGHBOR_LINKS",
    "NEIGHBOR_SEARCH_WIDTH",
    "NEIGHBOR_SEARCH_MAX_HOPS",
    "NEIGHBOR_ENTRY_POINTS",
    "NEIGHBOR_MAX_FANOUT",
    "NEIGHBOR_RELINK_DAYS",
    # How long the background-task run history behind the tasks page is kept.
    "TASK_RUN_HISTORY_DAYS",
    "DUPLICATE_COLLAPSE_DEFAULT",
]

DEFAULT_CONFIG = {
    "SOURCE_READ_INTERVAL_MINUTES": 60,
    "SOURCE_INGESTION_RUN_INTERVAL_SECONDS": 15,
    # Each run picks one due source with FOR UPDATE SKIP LOCKED, so runs never
    # collide over the same source; this just lets a few overlap.
    "SOURCE_INGESTION_MAX_CONCURRENCY": 3,
    "PYTEST_RUNTIME_TYPE": "local",
    "JWT_ALGORITHM": "HS256",
    "OLLAMA_PORT": 11434,
    # Context window (and physical batch size) used when embedding items.
    # Ollama defaults to 2048; items longer than that get a 500 "input too
    # large to process" and end up with no embedding. nomic-embed-text
    # supports up to 8192 tokens, so we raise the default to match.
    "OLLAMA_EMBEDDING_NUM_CTX": 8192,
    # The CLIP image-embedding service (src/image_embed). IMAGE_EMBED_HOST is
    # unset by default so a deployment without the service simply skips image
    # embeddings and falls back to the has-image presence flag; the bundled
    # docker-compose sets the host, enabling it out of the box. IMAGE_EMBED_MODEL
    # is the label the vectors are stored under and must match the model the
    # service actually runs.
    "IMAGE_EMBED_PORT": 8000,
    "IMAGE_EMBED_MODEL": "clip-ViT-B-32",
    "IMAGE_EMBED_TIMEOUT_SECONDS": 30,
    # Items missing an image embedding are retried on this interval, a batch at
    # a time. Image hosts fail transiently (rate limits, timeouts, expired CDN
    # URLs), so a single pass at start up leaves items permanently unembedded.
    # The batch is worked a few items at a time because the job spends nearly
    # all of its time waiting on image hosts; at one item at a time a backlog of
    # tens of thousands of pictures never catches up with ingestion.
    "IMAGE_EMBED_BACKFILL_INTERVAL_MINUTES": 15,
    "IMAGE_EMBED_BACKFILL_BATCH_SIZE": 500,
    "IMAGE_EMBED_BACKFILL_CONCURRENCY": 4,
    # How a failing item is retried. Plenty of preview images are gone for good
    # (expired reddit signatures, deleted uploads, hosts that answer a scraper
    # with HTML), so attempts are counted on the row: each failure pushes the
    # next try out exponentially -- IMAGE_EMBED_RETRY_MINUTES, doubling, capped
    # at IMAGE_EMBED_MAX_RETRY_MINUTES -- and after IMAGE_EMBED_MAX_ATTEMPTS the
    # item leaves the queue entirely. Without that, permanently broken images
    # fill every batch and the rest of the backlog is never reached.
    "IMAGE_EMBED_MAX_ATTEMPTS": 6,
    "IMAGE_EMBED_RETRY_MINUTES": 60,
    "IMAGE_EMBED_MAX_RETRY_MINUTES": 60 * 24 * 3,
    # Candidate embedding models for the prediction experiments. Only articles
    # someone has voted on are embedded with them, a batch per pass, and the
    # vectors are stored apart from the live ones (experiment_embeddings), so
    # the recommender is unaffected. Set either list to "" to stop that kind.
    # Image candidates must also be listed in the image service's
    # IMAGE_EMBED_EXTRA_MODELS, which is what lets it load them.
    "EXPERIMENT_TEXT_EMBEDDING_MODELS": (
        "qwen3-embedding:0.6b,embeddinggemma,mxbai-embed-large"
    ),
    "EXPERIMENT_IMAGE_EMBEDDING_MODELS": (
        "google/siglip2-base-patch16-224,openai/clip-vit-large-patch14,"
        "facebook/dinov2-base"
    ),
    "EXPERIMENT_EMBED_INTERVAL_MINUTES": 20,
    "EXPERIMENT_EMBED_BATCH_SIZE": 300,
    "EXPERIMENT_EMBED_MAX_ATTEMPTS": 3,
    # Preview images are downloaded with a browser user agent because image
    # CDNs (reddit's especially) answer non-browser agents with a 403 — the
    # image renders in the page but never reaches the embedding service.
    "IMAGE_FETCH_USER_AGENT": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    # Text-generation model used to propose CSS selectors when creating a
    # source from a bare website URL. Any Ollama chat model that supports
    # structured (JSON schema) output works; qwen3:4b is small and reliable.
    "OLLAMA_ANALYSIS_MODEL": "qwen3:4b",
    # Web pages are large even after condensing, so the analysis model gets a
    # bigger context window than Ollama's 2048 default. Also leaves room for
    # the thinking trace on reasoning models.
    "OLLAMA_ANALYSIS_NUM_CTX": 32768,
    "RSS_BRIDGE_PORT": 80,
    "RSSHUB_PORT": 1200,
    "REDLIB_PORT": 8080,
    "YTDLP_PORT": 8000,
    "RENDER_PORT": 8000,
    "BUILD_VERSION": "0.0.0-beta",
    "DB_PORT": 5432,
    "DB_USER": "aggy",
    "DB_NAME": "aggy",
    "JWT_EXPIRATION_DAYS": 7,
    "SIGNUP_ENABLED": True,
    "RANKING_INTERVAL_MINUTES": 15,
    # Reddit forces subreddit sources to "top today", which is fully covered by
    # checking roughly twice a day (12h); this keeps us well under Reddit's
    # anonymous request limits.
    "REDDIT_SOURCE_READ_INTERVAL_MINUTES": 720,
    # Adaptive global throttle for all reddit.com requests. The delay between
    # requests floats between the min (fastest we'll ever go) and max (deep
    # backoff), starting at the initial value; it shrinks cautiously on success
    # and grows exponentially on HTTP 429. Values are seconds.
    "REDDIT_MIN_REQUEST_INTERVAL_SECONDS": 2.0,
    "REDDIT_MAX_REQUEST_INTERVAL_SECONDS": 900.0,
    "REDDIT_INITIAL_REQUEST_INTERVAL_SECONDS": 5.0,
    # Reddit answers HTTP 403 ("Blocked") to endpoints it won't serve this host
    # at all -- typically the .json API from a datacenter IP, while the public
    # RSS feeds keep working. Waiting between those requests doesn't help, so
    # this many consecutive 403s stops that kind of request for a cooldown
    # instead, doubling on each re-trip up to the ceiling. Values are seconds.
    "REDDIT_BLOCK_THRESHOLD": 3,
    "REDDIT_BLOCK_COOLDOWN_SECONDS": 900.0,
    "REDDIT_MAX_BLOCK_COOLDOWN_SECONDS": 21600.0,
    "DISCOVERY_YOUTUBE_REQUEST_INTERVAL_SECONDS": 5.0,
    # Sites fail all at once: when a feed endpoint breaks it breaks for every
    # source pointing at it, and with one source popped per run those dead
    # sources crowd the healthy ones out of the schedule. This many consecutive
    # failures for a site stops its sources being attempted at all for a
    # cooldown, doubling on each re-trip up to the ceiling. The threshold is
    # above 1 so a single flaky fetch doesn't pause a working site, and the
    # ceiling is well under a day so a site that recovers overnight is picked
    # back up without anyone touching it. Values are seconds.
    "HOST_FAILURE_THRESHOLD": 5,
    "HOST_COOLDOWN_SECONDS": 600.0,
    "HOST_MAX_COOLDOWN_SECONDS": 14400.0,
    # Ingest attempts are logged per source per run to back the reliability
    # stats. At the default cadence that is a few thousand rows a day, so they
    # are pruned to this window.
    "SOURCE_ATTEMPT_HISTORY_DAYS": 30,
    "ATTEMPT_PRUNE_INTERVAL_MINUTES": 360,
    # Duplicate detection. Only items published within this many days of each
    # other are compared.
    # The same story republished months later is not a duplicate worth hiding,
    # and the window is what keeps the candidate set small.
    "DUPLICATE_WINDOW_DAYS": 7,
    # A backstop against a group running away. Groups are a star rather than a
    # transitive closure, which is the real guard; this catches the case where
    # a great many items genuinely share one canonical URL. An item that would
    # overflow a group is left ungrouped -- an uncollapsed duplicate is a far
    # cheaper mistake than a wrong collapse.
    "DUPLICATE_MAX_GROUP": 25,
    # Being unique is not always permanent. Most of the time the second copy's
    # own examination is what catches the pair, but an item DUPLICATE_MAX_GROUP
    # turned away from a group that has since shrunk is revisited by nothing
    # else, so items examined and found unique are looked at again once their
    # check is this old. Only with what is left of the similarity pass's batch,
    # so a busy install always spends its budget on new articles first.
    "DUPLICATE_RECHECK_DAYS": 3,
    # How alike two articles' text embeddings must be before the graph walk
    # calls them the same story. Deliberately high: the walk is approximate, so
    # a threshold that admits near-misses would collapse articles that merely
    # share a subject, and a wrong collapse hides an article the reader never
    # gets to see. An uncollapsed duplicate is the cheaper mistake, which is the
    # same bias the canonical-URL signal has.
    "DUPLICATE_SIMILARITY_THRESHOLD": 0.93,
    # The band the review queue draws its near-misses from, and the floor the
    # model is allowed to consider once one exists. Pairs between this and the
    # threshold are the ones the constant is deciding *badly* -- above it
    # everything is collapsed and below it nothing is, so neither tells you
    # anything about where the line should be. Without a model nothing in this
    # band is ever grouped, exactly as before.
    "DUPLICATE_CANDIDATE_FLOOR": 0.80,
    # How many pairs you have to judge before the model replaces the constant.
    # Low on purpose: a logistic regression over seven features is useful at
    # this size, and nobody is going to click through hundreds. It needs both
    # answers among them, which `dedup.model.train` enforces separately.
    "DUPLICATE_MODEL_MIN_LABELS": 12,
    # How sure the model has to be to collapse a pair. Above a half because
    # the bias that picked a high constant threshold has not changed: an
    # uncollapsed duplicate is a much cheaper mistake than an article you
    # never get to see.
    "DUPLICATE_MODEL_DECISION": 0.65,
    # How many of the 64 fingerprint bits two pictures may disagree on and
    # still be the same picture. A re-encode or resize moves a few bits; two
    # different pictures disagree on about 32. Kept well inside that gap.
    "DUPLICATE_IMAGE_MAX_DISTANCE": 6,
    # A picture smaller than this on its shorter side is an icon, an avatar or
    # a site badge, not a post, and is never matched on.
    "DUPLICATE_IMAGE_MIN_SIDE": 120,
    # A picture more than this many of your other articles share is a site's
    # stock banner or logo rather than one post seen twice, so it is not
    # matched on. Counted across every article that has a fingerprint, not
    # only those inside the window, because a logo repeats for months.
    "DUPLICATE_IMAGE_MAX_SHARED": 6,
    # The fingerprint pass. Only articles stored in the last
    # IMAGE_FINGERPRINT_DAYS are fingerprinted: older ones are outside every
    # duplicate window and outside what the duplicate picker offers.
    "IMAGE_FINGERPRINT_INTERVAL_MINUTES": 10,
    "IMAGE_FINGERPRINT_BATCH_SIZE": 300,
    "IMAGE_FINGERPRINT_CONCURRENCY": 4,
    "IMAGE_FINGERPRINT_DAYS": 30,
    "IMAGE_FINGERPRINT_MAX_ATTEMPTS": 3,
    # "Mark as duplicate" offers articles from this many days around the one
    # you are looking at, from every feed, read or not: the copy you remember
    # seeing is often one you already read and scrolled past.
    "DUPLICATE_PICKER_DAYS": 30,
    # The similarity pass: place articles in the neighbour graph, then group
    # the duplicates that finds.
    "NEIGHBOR_GRAPH_INTERVAL_MINUTES": 10,
    # How long one pass may run. A pass works until its queue is empty or this
    # runs out -- it is *not* capped at a number of articles. A fixed cap meant
    # an install with a backlog placed exactly that many and then sat idle for
    # the rest of the interval, so a corpus of fifty thousand would have taken
    # a month to catch up; given the interval to work in, it simply keeps going.
    #
    # Held clear of the next firing (at most 90% of the interval, whatever this
    # says) so two passes never overlap. Progress lives on the rows, so ending
    # on the deadline loses nothing: the next pass resumes where this one
    # stopped.
    "NEIGHBOR_GRAPH_TIME_BUDGET_SECONDS": 480,
    # How many rows of the queue to read at a time. A read-ahead size, not a
    # limit on the work: it only keeps a huge backlog from being pulled into
    # memory all at once.
    "NEIGHBOR_GRAPH_BATCH_SIZE": 300,
    # How many nearest articles each one records. Five is enough to walk on and
    # enough to show beside an article; the cost of more is paid on every
    # ingest, in edges written and vectors fetched per hop. An article stays on
    # the queue until it holds this many, or until the feed turns out to be too
    # small to give it that many.
    "NEIGHBOR_LINKS": 5,
    # How many candidates a walk carries. Above NEIGHBOR_LINKS it keeps
    # runners-up alive as places to explore from, which is what lets a walk
    # cross a small ridge instead of stopping on top of it.
    "NEIGHBOR_SEARCH_WIDTH": 12,
    # A hard ceiling on expansions per walk, so an oddly shaped graph cannot
    # turn one article's placement into a scan of the feed.
    "NEIGHBOR_SEARCH_MAX_HOPS": 48,
    # Where each walk starts: half the most recently linked articles (feeds
    # arrive in topical bursts) and half at random (so the walk is not always
    # exploring the same corner).
    "NEIGHBOR_ENTRY_POINTS": 4,
    # How many of the articles pointing *at* a node are followed when the walk
    # expands it. A hub can be named by hundreds of others, and expanding all of
    # them is the scan the graph exists to avoid.
    "NEIGHBOR_MAX_FANOUT": 24,
    # How often a node may be re-walked. Every new article dirties the
    # neighbours it displaced, and an article whose link list came up short
    # stays queued until it fills, so without a cooldown a busy feed would
    # re-walk its popular nodes on every pass and never reach its backlog.
    # Lower it to converge a thin graph faster, at the cost of walking more.
    "NEIGHBOR_RELINK_DAYS": 2,
    # One row per pass of every background job, so the tasks page can show how
    # often things run and how long they take. A week is enough to see a daily
    # rhythm; the rows are small but there is one per source per ingest cycle.
    "TASK_RUN_HISTORY_DAYS": 7,
    # Whether the feed collapses duplicate groups by default. The API and the
    # UI can both ask for the full list instead.
    "DUPLICATE_COLLAPSE_DEFAULT": True,
}

FALSEY_STRINGS = {"", "0", "false", "no", "off"}


class ConfigError(Exception):
    """Custom exception for configuration errors."""

    pass


# Sentinel distinguishing "no default given" from an explicit default of None,
# so config.get(key, None) on an unset optional key returns None instead of
# raising (which aborted ingestion on deployments without e.g. Ollama).
_UNSET = object()


class Config:
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self):
        self.config = {}

    def get(self, key, default=_UNSET):
        if key not in KNOWN_CONFIG_VALUES:
            raise ConfigError(
                f"Tried to get unknown configuration key: '{key}'. Are you sure this is correct?"
            )

        if key not in self.config:
            env_value = os.getenv(key)
            if env_value is not None:
                self.config[key] = env_value
            elif key in DEFAULT_CONFIG:
                self.config[key] = DEFAULT_CONFIG[key]
            elif default is not _UNSET:
                return default
            else:
                raise ConfigError(
                    f"Tried to get unset known configuration key: '{key}' with no default value"
                )

        return self.config[key]

    def get_int(self, key, default=_UNSET):
        # env values always come back as strings; coerce for numeric config
        return int(self.get(key, default=default))

    def get_float(self, key, default=_UNSET):
        # env values always come back as strings; coerce for numeric config
        return float(self.get(key, default=default))

    def get_bool(self, key, default=_UNSET):
        value = self.get(key, default=default)
        if isinstance(value, str):
            return value.strip().lower() not in FALSEY_STRINGS
        return bool(value)

    def set(self, key, value):
        self.config[key] = value


config = Config()
