from datetime import datetime
from typing import List, Optional

from .base import BaseRouteModel


class SourceSuggestionResponse(BaseRouteModel):
    """One source aggy suggests adding to a feed."""

    candidate_key: str
    # "subreddit", "youtube_channel", "domain", ...
    kind: str
    label: str
    # how it would be followed, e.g. "Reddit Subreddit" or "RSS feed"
    source_type: str
    # how well its best recent post matches the feed: the model's predicted
    # vote (-1..+1) as 0-100, so 50 is a toss-up and 100 a certain upvote
    best_percent: int
    best_title: Optional[str] = None
    best_url: Optional[str] = None
    # of the posts judged, how many lean towards an upvote
    sample_hits: int
    sample_size: int
    # why it was a candidate, in a sentence
    why: str
    # a few titles of the upvoted articles that pointed at it
    titles: List[str] = []
    checked_at: datetime


class SourceSuggestionsResponse(BaseRouteModel):
    # the best few, ranked by their best post
    suggestions: List[SourceSuggestionResponse]
    # how many suggestions the feed has in all; the rest show as these are answered
    total: int = 0
    # votes in this feed, and how many a feed needs before it gets suggestions
    votes: int
    votes_needed: int
    # a pass is running for this account right now
    checking: bool
    last_checked_at: Optional[datetime] = None
