-- Where an upvoted article is talked about or shown elsewhere: the signals
-- that take a request to collect.
--
-- ``item_mentions.origin`` says how a mention was found. "link" is the
-- original kind, read from the article's own text at no cost. The others each
-- cost one request, made only for upvoted articles and through the same rate
-- limits as ingestion:
--
--   "reddit_discussion"  a subreddit where the same link was also posted
--                        (reddit's "other discussions")
--   "youtube_related"    a channel YouTube shows next to an upvoted video
--   "video_link"         the channel behind a video an article embeds or links
--
-- An article is looked up once per site; the two timestamps on ``items`` mark
-- it as done, separately, because reddit refusing its JSON API (common on
-- datacenter addresses) must not hold the YouTube lookups back or the other
-- way round.

ALTER TABLE item_mentions ADD COLUMN origin TEXT NOT NULL DEFAULT 'link';

ALTER TABLE items ADD COLUMN reddit_related_at TIMESTAMPTZ;
ALTER TABLE items ADD COLUMN youtube_related_at TIMESTAMPTZ;
