"""The stage 5a exit gate's score (PRD v2: "Partners confirm at least 80% of suggested groups
without edits"), as the founder decided on 16 Dec 2026 (F2, ADR-023 section 4).

score = confirmed without edit / decided suggestions, where a decided suggestion is one that
was confirmed (with or without edits) or rejected. A merge counts as an edit: the groups merged
away are rejected (``merged_into`` set) and count against the score, and the target is marked
edited, so its confirmation is not "without edit". Suggestions nobody has decided on yet are
left out. Manual groups were never suggested and shared groups are infrastructure (ambiguity
A2), so neither counts.

Pure: stage 4 reports it; stage 2 only records what it needs.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

NOT_SUGGESTIONS = frozenset({"manual", "shared"})


@dataclass(frozen=True)
class GateRow:
    signal: str
    status: str
    confirmed_without_edit: bool | None
    merged_into: str | None


@dataclass(frozen=True)
class Gate:
    confirmed_without_edit: int
    decided: int

    @property
    def score(self) -> float | None:
        """None when nothing has been decided yet."""
        return self.confirmed_without_edit / self.decided if self.decided else None


def is_decided(row: GateRow) -> bool:
    """A suggestion someone confirmed (with or without edits) or rejected."""
    if row.signal in NOT_SUGGESTIONS:
        return False
    if row.status == "rejected":
        return True
    return row.status == "confirmed" and row.confirmed_without_edit is not None


def exit_gate(rows: Iterable[GateRow]) -> Gate:
    clean = decided = 0
    for row in rows:
        if is_decided(row):
            decided += 1
            clean += int(row.status == "confirmed" and bool(row.confirmed_without_edit))
    return Gate(confirmed_without_edit=clean, decided=decided)
