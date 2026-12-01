-- Pairs you skipped in the duplicate review queue.
--
-- Some pairs cannot honestly be called either way: two long text posts that
-- cover the same thing in different words, say. Forcing "same" or
-- "different" there would put a guess into the training labels, and leaving
-- the pair in the queue would put it back at the top every time, because the
-- queue shows the pairs closest to the decision line first, which is exactly
-- where an undecidable pair sits.
--
-- A skip is not a verdict. It is kept apart from duplicate_labels so the
-- model never trains on it and detection never obeys it; all it does is keep
-- the pair out of the review queue. Judging the pair later (from the picker,
-- say) records a real label as usual.
--
-- Pairs are stored sorted, one row per unordered pair, as in V26.
CREATE TABLE duplicate_skips (
    user_hash  TEXT NOT NULL REFERENCES users(name_hash) ON DELETE CASCADE,
    left_hash  TEXT NOT NULL REFERENCES items(url_hash) ON DELETE CASCADE,
    right_hash TEXT NOT NULL REFERENCES items(url_hash) ON DELETE CASCADE,
    skipped_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    PRIMARY KEY (user_hash, left_hash, right_hash),
    CHECK (left_hash < right_hash)
);
