-- Make opening a feed, and changing its filters, a cheap query.
--
-- Measured on a 25,000 article feed, the article list took about 1.7 s per
-- page, and most of that was work the database did not need to do:
--
--   * Each row's source name came from source_items, whose only index leads
--     with source_hash. Looking up "which source brought this article" could
--     not use it, so the planner tried every source in the feed against every
--     article: hundreds of thousands of probes for one page of 20. The index
--     below answers it with one lookup per article.
--
--   * The post type filter (image, video, link, text) ran regular expressions
--     over every article's body on every request, including a tag-stripping
--     regexp_replace for the text length. Those answers only change when the
--     article itself changes, so they are stored as generated columns that
--     Postgres keeps in step on every insert and update. The filter is then a
--     test of a few booleans.

CREATE INDEX source_items_item_idx
    ON source_items (user_hash, feed_hash, item_url_hash, source_hash);

-- user_item_votes is DISTINCT ON (user_hash, item_url_hash) ordered by
-- score_date over the voted rows; this is that view's order, so it reads
-- straight off the index rather than sorting every vote first.
CREATE INDEX item_states_votes_idx
    ON item_states (user_hash, item_url_hash, score_date DESC NULLS LAST)
    WHERE score IS NOT NULL;

-- Kept in step with post_type_sql in db/feed.py: MEDIA_TYPES_IMAGE,
-- MEDIA_TYPES_VIDEO, HAS_IMAGE_SQL, _PLAYABLE_URL_SQL and _BODY_TEXT_SQL.
-- body_chars is stored rather than an is_text flag so TEXT_BODY_MIN_CHARS can
-- change in Python without a migration.
--
-- Adding stored generated columns rewrites the items table once, so this
-- migration takes a little while on a large install.
ALTER TABLE items
    ADD COLUMN has_image BOOLEAN GENERATED ALWAYS AS (
        COALESCE(media @> '[{"type": "image"}]'::jsonb
              OR media @> '[{"type": "gif"}]'::jsonb, FALSE)
        OR image_url IS NOT NULL
        OR COALESCE(content ~* '<img\s', FALSE)
    ) STORED,
    ADD COLUMN has_video BOOLEAN GENERATED ALWAYS AS (
        COALESCE(media @> '[{"type": "video"}]'::jsonb
              OR media @> '[{"type": "gif"}]'::jsonb
              OR media @> '[{"type": "stream"}]'::jsonb
              OR media @> '[{"type": "embed"}]'::jsonb, FALSE)
        OR url ~* '^https?://(www\.|m\.)?(youtube\.com|youtu\.be|youtube-nocookie\.com)/'
        OR url ~* '\.(mp4|webm)(\?|$)'
    ) STORED,
    ADD COLUMN has_link_media BOOLEAN GENERATED ALWAYS AS (
        COALESCE(media @> '[{"type": "link"}]'::jsonb, FALSE)
    ) STORED,
    ADD COLUMN body_chars INTEGER GENERATED ALWAYS AS (
        length(btrim(regexp_replace(COALESCE(content, excerpt, ''), '<[^>]*>', ' ', 'g')))
    ) STORED;
