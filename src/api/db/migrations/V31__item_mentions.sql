-- What each article links to or mentions: the raw material for suggesting
-- new sources.
--
-- One row per (article, kind, target): ``kind`` is what sort of place it is
-- ("domain", "subreddit", "reddit_user", "youtube_channel", "youtube_video",
-- "bluesky") and ``target`` its normalised name ("example.com",
-- "r/selfhosted", "@handle"). ``example_url`` is one link that produced it, so
-- a suggestion can be resolved from a real URL rather than a reconstructed
-- one.
--
-- Mentions are a property of the article, not of who reads it, so the table is
-- user-independent like ``items``; a feed's view of them is a join through
-- feed_items and the votes.
--
-- ``items.mentions_at`` marks an article as read for mentions. A re-scrape
-- clears it so changed content is read again.

CREATE TABLE item_mentions (
    item_url_hash TEXT NOT NULL REFERENCES items(url_hash) ON DELETE CASCADE,
    kind          TEXT NOT NULL,
    target        TEXT NOT NULL,
    example_url   TEXT NOT NULL,
    PRIMARY KEY (item_url_hash, kind, target)
);

CREATE INDEX item_mentions_target_idx ON item_mentions(kind, target);

ALTER TABLE items ADD COLUMN mentions_at TIMESTAMPTZ;

CREATE INDEX items_mentions_pending_idx ON items(created_at DESC)
    WHERE mentions_at IS NULL;
