"""Mark as duplicate: the candidates offered, and the merge that follows."""

from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel

from .base import BaseRouteModel


class DuplicateReason(BaseModel):
    # same_picture, similar_picture, similar_text or similar_title
    kind: str
    # 0 to 1: how alike, by that measurement
    value: float


class DuplicateCandidateResponse(BaseRouteModel):
    item_hash: str
    item_url: str
    item_title: Optional[str] = None
    item_thumbnail_url: Optional[str] = None
    item_date_published: Optional[datetime] = None
    item_source_name: Optional[str] = None
    item_feed_name: Optional[str] = None
    item_is_read: bool = False
    # Already in a group of its own: picking it merges into that group.
    item_duplicate_group: Optional[str] = None
    item_duplicate_count: int = 0
    score: float
    reasons: List[DuplicateReason]


class DuplicateCandidatesResponse(BaseRouteModel):
    item_hash: str
    # How many days either side were searched; None when it was every article.
    window_days: Optional[int] = None
    candidates: List[DuplicateCandidateResponse]


class DuplicateUndoRow(BaseModel):
    item_url_hash: str
    group_hash: Optional[str] = None
    signal: Optional[str] = None
    confidence: Optional[float] = None
    existed: bool = True


class DuplicateUndo(BaseModel):
    """Everything a merge changed, as it was before. Handed back to the page
    so Undo needs no memory on the server."""

    label: Optional[bool] = None
    pair: List[str]
    rows: List[DuplicateUndoRow]


class DuplicateUndoSteps(BaseModel):
    """Every merge one "Merge selected" made, in the order it made them.
    Undo walks them backwards, so each step finds the state it recorded."""

    steps: List[DuplicateUndo]


class MarkDuplicateRequest(BaseModel):
    item_url_hash: str
    # One or more articles you picked as copies of this one.
    other_hashes: List[str]


class DuplicateMergeResponse(BaseRouteModel):
    # merged, or unchanged when every pick was already in this one's group
    outcome: str
    group_hash: Optional[str] = None
    # How many of the picks were newly merged.
    merged: int = 0
    undo: DuplicateUndoSteps


class DuplicateUndoResponse(BaseRouteModel):
    restored: int
