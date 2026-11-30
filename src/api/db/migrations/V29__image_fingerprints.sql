-- A fingerprint of what each article's preview picture looks like.
--
-- The same picture posted to two subreddits arrives as two articles with
-- different URLs, different titles, and usually different files: each upload
-- is re-encoded and resized by the host, so the bytes never match. Neither the
-- canonical-URL signal nor the text embedding can see that they are the same
-- post, because the only thing they share is the picture.
--
-- ``image_hash`` is a 64 bit difference hash (dHash) of the picture: the image
-- is shrunk to 9x8 grey pixels and each bit says whether a pixel is brighter
-- than its right-hand neighbour. Re-encoding, resizing and light compression
-- move a handful of bits at most, while two different pictures differ in about
-- half of them, so the Hamming distance between two hashes is a direct reading
-- of "is this the same picture". Stored as BIGINT because Postgres can XOR and
-- count bits on one without any extension.
--
-- Width and height are kept because the size is half of how a site logo is
-- told apart from a repost (see dedup/detect.py): icons are small.
--
-- image_hash_at is when the fingerprint pass last looked at this article,
-- found picture or not, and is the pass's work queue. image_hash_attempts
-- backs off pictures that cannot be fetched. A re-scrape that finds a new
-- picture clears all of it, so the new picture is fingerprinted afresh.
--
-- Note there is no V15; the gap is deliberate (see V19).
ALTER TABLE items
    ADD COLUMN image_hash          BIGINT,
    ADD COLUMN image_width         INTEGER,
    ADD COLUMN image_height        INTEGER,
    ADD COLUMN image_hash_at       TIMESTAMPTZ,
    ADD COLUMN image_hash_attempts SMALLINT NOT NULL DEFAULT 0;

-- Exact-match lookups and "which articles have a fingerprint at all". Near
-- matches are found by scanning one account's articles inside the duplicate
-- window, which is small enough that no bit-level index is needed.
CREATE INDEX items_image_hash_idx ON items(image_hash)
    WHERE image_hash IS NOT NULL;

-- The fingerprint pass's queue: recent articles not yet looked at.
CREATE INDEX items_image_hash_pending_idx ON items(created_at DESC)
    WHERE image_hash_at IS NULL;
