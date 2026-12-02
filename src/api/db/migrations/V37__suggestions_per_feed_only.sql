-- Suggestions now come only from a feed's own articles and are judged only by
-- that feed's model. Nothing is suggested because another feed follows it,
-- and nothing found in one feed is passed on to another.
--
-- Clear what the old rules produced so nothing from them lingers:
--   * sources suggested because they are followed in another feed;
--   * suggestions placed in a feed other than the one whose articles led to
--     them, and the "fits another feed better" verdicts that went with them;
--   * "not a fit" verdicts, so candidates are judged again against the lower
--     bar now rather than in a month.
-- Answers a person gave (added, dismissed) to ordinary suggestions are kept.

DELETE FROM source_suggestions WHERE kind = 'followed';

DELETE FROM source_suggestions
WHERE status IN ('better_elsewhere', 'not_a_fit');

DELETE FROM source_suggestions
WHERE status = 'suggested'
  AND evidence->>'found_in_feed' IS NOT NULL
  AND evidence->>'found_in_feed' <> feed_hash;
