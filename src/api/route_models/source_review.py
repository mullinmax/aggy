from typing import List

from .base import BaseRouteModel
from .source import SourceRouteModel


class SourceReviewReason(BaseRouteModel):
    # "quiet", "broken" or "downvoted"
    kind: str
    # one sentence for the card, e.g. "Nothing new published in 140 days."
    summary: str


class SourceReviewResponse(BaseRouteModel):
    """A source the review thinks is worth reconsidering, and why."""

    source: SourceRouteModel
    reasons: List[SourceReviewReason]

    @classmethod
    def from_row(cls, feed_hash: str, row: dict):
        return cls(
            source=SourceRouteModel.from_stats_row(feed_hash, row),
            reasons=[SourceReviewReason(**r) for r in row["reasons"]],
        )
