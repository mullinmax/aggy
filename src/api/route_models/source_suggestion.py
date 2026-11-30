from datetime import datetime
from typing import List, Optional

from .base import BaseRouteModel


class SourceSuggestionResponse(BaseRouteModel):
    """One source aggy suggests adding to a feed."""

    candidate_key: str
    # "subreddit", "youtube_channel", "domain", ..., or "followed"
    kind: str
    label: str
    # how it would be followed, e.g. "Reddit Subreddit" or "RSS feed"
    source_type: str
    # of the posts judged, how many would rank in the top half of this feed
    sample_hits: int
    sample_size: int
    # why it was a candidate, in a sentence
    why: str
    # a few titles of the upvoted articles that pointed at it
    titles: List[str] = []
    # set when it's a source the person follows in another feed
    followed_in_feed_name: Optional[str] = None
    # set when another feed's upvotes found it and this feed's model fits it best
    found_in_feed_name: Optional[str] = None
    checked_at: datetime


class SourceSuggestionsResponse(BaseRouteModel):
    suggestions: List[SourceSuggestionResponse]
    # votes in this feed, and how many a feed needs before it gets suggestions
    votes: int
    votes_needed: int
    # a pass is running for this account right now
    checking: bool
    last_checked_at: Optional[datetime] = None
