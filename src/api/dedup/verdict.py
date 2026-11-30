"""What clicking the check or the x actually does.

A verdict is recorded either way -- that is the training label, and the
instruction detection obeys from then on (see ``dedup.labels``). What varies is
what happens to the grouping in front of you, and the rule is that the click
does what it looks like it does: reject a collapse and the hidden article comes
back, confirm a pair the feed is showing twice and it stops showing it twice.

The one thing a verdict will not do is merge two established groups. You judged
one pair; a merge would assert that every member of one group is the same story
as every member of the other, which is the transitive closure the star topology
exists to prevent (see V21). The label is still recorded, so detection will act
on that pair the moment the star rule is satisfied honestly.
"""

import logging
from typing import Optional

from db.base import get_db_con
from db.propagation import inherit_votes_from_duplicates

from .detect import DuplicateMatch, record_membership
from .labels import forget_label, label_for, record_label

# A group built from your own verdict rather than from a signal. Its confidence
# is a flat 1.0 for the same reason the canonical-URL signal's is: you looked
# at both articles, and there is no measurement here to be uncertain about.
SIGNAL_CONFIRMED = "confirmed"
CONFIRMED_CONFIDENCE = 1.0


def _membership(cur, user_hash: str, url_hash: str) -> Optional[str]:
    cur.execute(
        "SELECT group_hash FROM item_duplicates "
        "WHERE user_hash = %s AND item_url_hash = %s",
        (user_hash, url_hash),
    )
    row = cur.fetchone()
    return None if row is None else row["group_hash"]


def _published(cur, url_hash: str):
    cur.execute(
        "SELECT COALESCE(date_published, created_at) AS published "
        "FROM items WHERE url_hash = %s",
        (url_hash,),
    )
    row = cur.fetchone()
    return None if row is None else row["published"]


def _split_out(cur, user_hash: str, url_hash: str) -> None:
    """Take one article out of its group.

    It becomes "examined, and not a duplicate of anything", which is what
    ``item_duplicates`` has always meant by a NULL group_hash -- so it reappears
    in the feed and stays in the re-sweep queue like any other single article.
    Its checked_at moves so the re-sweep does not pick it straight back up.

    The votes it inherited while grouped are left alone. A vote is a fact about
    an article you now say is its own article, and quietly withdrawing it would
    change your own ranking as a side effect of a correction about something
    else.
    """
    cur.execute(
        "UPDATE item_duplicates "
        "SET group_hash = NULL, signal = NULL, confidence = NULL, checked_at = NOW() "
        "WHERE user_hash = %s AND item_url_hash = %s",
        (user_hash, url_hash),
    )


def apply_verdict(
    user_hash: str, candidate_hash: str, anchor_hash: str, is_duplicate: bool
) -> str:
    """Record your verdict on a pair and make the feed agree with it.

    Returns what it did, so the page can say so: ``split``, ``grouped``,
    ``unchanged``.
    """
    record_label(user_hash, candidate_hash, anchor_hash, is_duplicate)

    with get_db_con() as cur:
        candidate_group = _membership(cur, user_hash, candidate_hash)
        anchor_group = _membership(cur, user_hash, anchor_hash)

        if not is_duplicate:
            if candidate_group is None or candidate_group != anchor_group:
                # A near-miss you agreed was a near-miss. Nothing was
                # collapsed, so there is nothing to undo.
                return "unchanged"
            # The queue only ever offers a member against its own group's
            # representative, so the one to take out is the candidate. Taking
            # out a representative would leave its group without the row that
            # makes it exist.
            if candidate_hash == candidate_group:
                logging.warning(
                    "Refusing to split a group's representative out of itself "
                    f"({candidate_hash[:12]})"
                )
                return "unchanged"
            _split_out(cur, user_hash, candidate_hash)
            return "split"

        if candidate_group is not None and candidate_group == anchor_group:
            return "unchanged"  # already collapsed; the label just confirms it

        if candidate_group is not None and anchor_group is not None:
            # Two established groups. See the module docstring: one pair is not
            # grounds for asserting every cross-pair between them.
            return "unchanged"

        joiner, group = (
            (candidate_hash, anchor_group)
            if anchor_group is not None
            else (anchor_hash, candidate_group)
            if candidate_group is not None
            else (None, None)
        )
        if group is not None:
            # Joining an existing group means matching its representative, and
            # you judged this pair, not that one. When the article you compared
            # against is the representative those are the same statement; when
            # it is a member, they are not, so the label is left to detection
            # to act on once the star rule is genuinely satisfied.
            other = anchor_hash if joiner == candidate_hash else candidate_hash
            if other != group:
                return "unchanged"
            match = DuplicateMatch(
                user_hash=user_hash,
                group_hash=group,
                signal=SIGNAL_CONFIRMED,
                confidence=CONFIRMED_CONFIDENCE,
                members=(joiner,),
            )
        else:
            # Neither is grouped, so the two of them start one, anchored by
            # whichever was published first -- the same rule both signals use,
            # so a group's identity never depends on the order things happened.
            pair = sorted(
                (
                    (_published(cur, candidate_hash), candidate_hash),
                    (_published(cur, anchor_hash), anchor_hash),
                ),
                key=lambda entry: (entry[0] is None, entry[0], entry[1]),
            )
            match = DuplicateMatch(
                user_hash=user_hash,
                group_hash=pair[0][1],
                signal=SIGNAL_CONFIRMED,
                confidence=CONFIRMED_CONFIDENCE,
                members=(pair[1][1],),
            )

        record_membership(cur, match)

    # A vote is about the content, so it covers every copy of it. Every row the
    # match wrote is newly grouped and can inherit, which for a group the two
    # of them just started means both of them. Done after the transaction
    # above, like the detector's own path, so a failure here cannot undo the
    # grouping.
    for url_hash in match.rows:
        inherit_votes_from_duplicates(user_hash, url_hash)
    return "grouped"


# ---------------------------------------------------------------------------
# "This is a copy of that one": a merge you asked for by name.
#
# The review queue above asks a question about a pair detection chose, so it
# keeps detection's rules: one pair is not grounds for joining two groups, and
# joining a group means matching its representative. The duplicate picker is
# different. You opened an article, said "I have seen this", and picked the
# other copy yourself, so the merge does what you asked even when detection's
# rules would have declined it:
#
#   * neither article grouped: the two start a group, the earlier published
#     anchoring it, as everywhere else;
#   * one grouped: the other joins that group, whichever member you picked;
#   * both grouped, in different groups: the smaller group folds into the
#     larger, keeping the larger one's representative, because you just said
#     the two stories are one story.
#
# Every row it changes is returned as it was before, so the page can offer
# Undo without the server having to remember anything.
# ---------------------------------------------------------------------------


def _row(cur, user_hash: str, url_hash: str) -> dict:
    cur.execute(
        "SELECT item_url_hash, group_hash, signal, confidence FROM item_duplicates "
        "WHERE user_hash = %s AND item_url_hash = %s",
        (user_hash, url_hash),
    )
    row = cur.fetchone()
    if row is None:
        # never examined: "no row" and "ungrouped" read the same to the feed
        return {
            "item_url_hash": url_hash,
            "group_hash": None,
            "signal": None,
            "confidence": None,
            "existed": False,
        }
    return dict(row, existed=True)


def _members(cur, user_hash: str, group_hash: str) -> list:
    cur.execute(
        "SELECT item_url_hash, group_hash, signal, confidence FROM item_duplicates "
        "WHERE user_hash = %s AND group_hash = %s",
        (user_hash, group_hash),
    )
    return [dict(row, existed=True) for row in cur.fetchall()]


def _write(cur, user_hash: str, url_hash: str, group_hash, signal, confidence):
    cur.execute(
        "INSERT INTO item_duplicates "
        "(user_hash, item_url_hash, group_hash, signal, confidence) "
        "VALUES (%s, %s, %s, %s, %s) "
        "ON CONFLICT (user_hash, item_url_hash) DO UPDATE SET "
        "group_hash = EXCLUDED.group_hash, signal = EXCLUDED.signal, "
        "confidence = EXCLUDED.confidence, checked_at = NOW()",
        (user_hash, url_hash, group_hash, signal, confidence),
    )


def merge_duplicates(user_hash: str, url_hash: str, other_hash: str) -> dict:
    """Make two articles one, because you said they are.

    Returns ``{"outcome", "group_hash", "undo"}``. ``outcome`` is ``merged``
    or ``unchanged`` (already one group). ``undo`` is what ``undo_merge``
    needs to put everything back: the earlier state of every row this changed,
    and the verdict you had given on this pair before, if any.
    """
    with get_db_con() as cur:
        previous_label = label_for(cur, user_hash, url_hash, other_hash)
    record_label(user_hash, url_hash, other_hash, True)
    undo = {"label": previous_label, "pair": [url_hash, other_hash], "rows": []}

    with get_db_con() as cur:
        mine = _row(cur, user_hash, url_hash)
        theirs = _row(cur, user_hash, other_hash)

        if mine["group_hash"] is not None and mine["group_hash"] == theirs["group_hash"]:
            return {"outcome": "unchanged", "group_hash": mine["group_hash"], "undo": undo}

        changed = []  # (before, group_hash, signal, confidence)
        if mine["group_hash"] is None and theirs["group_hash"] is None:
            ordered = sorted(
                (
                    (_published(cur, url_hash), url_hash, mine),
                    (_published(cur, other_hash), other_hash, theirs),
                ),
                key=lambda entry: (entry[0] is None, entry[0], entry[1]),
            )
            group = ordered[0][1]
            for _, _, before in ordered:
                changed.append((before, group, SIGNAL_CONFIRMED, CONFIRMED_CONFIDENCE))
        elif mine["group_hash"] is None or theirs["group_hash"] is None:
            joiner, group = (
                (mine, theirs["group_hash"])
                if mine["group_hash"] is None
                else (theirs, mine["group_hash"])
            )
            changed.append((joiner, group, SIGNAL_CONFIRMED, CONFIRMED_CONFIDENCE))
        else:
            mine_members = _members(cur, user_hash, mine["group_hash"])
            their_members = _members(cur, user_hash, theirs["group_hash"])
            # The larger group keeps its identity; ties go to the group of the
            # article you picked, which is the one you said you saw first.
            keep, fold = (
                (their_members, mine_members)
                if len(their_members) >= len(mine_members)
                else (mine_members, their_members)
            )
            group = keep[0]["group_hash"]
            for before in fold:
                # the folded rows keep the signal that grouped them, except the
                # pair you named, which is now grouped on your word
                named = before["item_url_hash"] in (url_hash, other_hash)
                changed.append(
                    (
                        before,
                        group,
                        SIGNAL_CONFIRMED if named else before["signal"],
                        CONFIRMED_CONFIDENCE if named else before["confidence"],
                    )
                )

        for before, group_hash, signal, confidence in changed:
            _write(cur, user_hash, before["item_url_hash"], group_hash, signal, confidence)
            undo["rows"].append(
                {
                    "item_url_hash": before["item_url_hash"],
                    "group_hash": before["group_hash"],
                    "signal": before["signal"],
                    "confidence": before["confidence"],
                    "existed": before["existed"],
                }
            )

    for row in undo["rows"]:
        inherit_votes_from_duplicates(user_hash, row["item_url_hash"])
    return {"outcome": "merged", "group_hash": group, "undo": undo}


def merge_many(user_hash: str, url_hash: str, others) -> dict:
    """``merge_duplicates`` for several picks at once.

    Each pick is merged in turn, so the second joins whatever group the first
    left behind, and every pick ends up in one group with this article.
    Returns ``{"outcome", "group_hash", "merged", "undo"}``, where ``undo``
    holds every step's undo in the order the merges happened; reversing them
    in the opposite order puts everything back.
    """
    steps = []
    merged = 0
    group_hash = None
    for other in others:
        result = merge_duplicates(user_hash, url_hash, other)
        steps.append(result["undo"])
        group_hash = result["group_hash"]
        merged += result["outcome"] == "merged"
    return {
        "outcome": "merged" if merged else "unchanged",
        "group_hash": group_hash,
        "merged": merged,
        "undo": {"steps": steps},
    }


def undo_merge(user_hash: str, undo: dict) -> int:
    """Put back what ``merge_duplicates`` changed. Returns how many rows.

    Only rows of this account are touched, whatever the payload says, so the
    worst a forged payload can do is regroup the caller's own articles.
    Votes inherited during the merge are left alone, for the reason
    ``_split_out`` gives.
    """
    rows = undo.get("rows") or []
    restored = 0
    with get_db_con() as cur:
        for row in rows:
            url_hash = row.get("item_url_hash")
            if not url_hash:
                continue
            if row.get("existed"):
                cur.execute(
                    "UPDATE item_duplicates SET group_hash = %s, signal = %s, "
                    "confidence = %s, checked_at = NOW() "
                    "WHERE user_hash = %s AND item_url_hash = %s",
                    (
                        row.get("group_hash"),
                        row.get("signal"),
                        row.get("confidence"),
                        user_hash,
                        url_hash,
                    ),
                )
            else:
                cur.execute(
                    "DELETE FROM item_duplicates "
                    "WHERE user_hash = %s AND item_url_hash = %s",
                    (user_hash, url_hash),
                )
            restored += cur.rowcount

    pair = undo.get("pair") or []
    if len(pair) == 2:
        if undo.get("label") is None:
            forget_label(user_hash, pair[0], pair[1])
        else:
            record_label(user_hash, pair[0], pair[1], bool(undo["label"]))
    return restored
