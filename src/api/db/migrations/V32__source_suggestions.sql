-- Sources aggy suggests adding to a feed, and what became of each.
--
-- One row per (feed, candidate). ``candidate_key`` names the candidate the
-- same way however it was found: "subreddit:r/homelab", "domain:example.com",
-- or "source:<feed hash>:<source hash>" for a source followed in another feed.
--
-- ``status`` is where the candidate stands:
--   suggested         shown in the feed's Add Source window
--   not_a_fit         the feed's model didn't rate its recent posts well
--   better_elsewhere  another feed's model rated it clearly better
--   unresolvable      no feed, template or video listing could follow it
--   error             fetching or scoring it failed; retried later
--   added             the person added it
--   dismissed         the person chose "Not interested"
-- added and dismissed are final. The rest are checked again after a while,
-- because a source's recent posts and the feed's votes both change.

CREATE TABLE source_suggestions (
    user_hash      TEXT NOT NULL,
    feed_hash      TEXT NOT NULL,
    candidate_key  TEXT NOT NULL,
    -- the mention kind ("subreddit", "domain", ...) or "followed"
    kind           TEXT NOT NULL,
    label          TEXT NOT NULL,
    status         TEXT NOT NULL,
    -- the SourceOption that would follow it (mention candidates)
    option         JSONB,
    -- for "followed": the source it copies
    origin_feed_hash   TEXT,
    origin_source_hash TEXT,
    -- why it was a candidate: vote counts and a few article titles
    evidence       JSONB,
    sample_size    INTEGER,
    -- sample posts that would rank in the top half of this feed
    sample_hits    INTEGER,
    -- the feed it fits better, for better_elsewhere
    better_feed_hash TEXT,
    detail         TEXT,
    checked_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    decided_at     TIMESTAMPTZ,
    PRIMARY KEY (user_hash, feed_hash, candidate_key),
    FOREIGN KEY (user_hash, feed_hash)
        REFERENCES feeds(user_hash, name_hash) ON DELETE CASCADE,
    CONSTRAINT source_suggestions_status_check CHECK (status IN (
        'suggested', 'not_a_fit', 'better_elsewhere', 'unresolvable',
        'error', 'added', 'dismissed'))
);

CREATE INDEX source_suggestions_shown_idx
    ON source_suggestions(user_hash, feed_hash) WHERE status = 'suggested';
