-- Sources a person can stop checking, and the "consider removing" review.
--
-- ``paused_at`` set means "stop checking this source": it keeps its articles
-- and its place in the feed, but the ingest queue and the manual "check every
-- source" pass both leave it alone. NULL is the normal, checked state.
--
-- ``review_snoozed_until`` is the "Keep it" answer on a removal suggestion:
-- until then the source is not suggested for removal again, whatever its
-- numbers say.

ALTER TABLE sources
    ADD COLUMN paused_at            TIMESTAMPTZ,
    ADD COLUMN review_snoozed_until TIMESTAMPTZ;
