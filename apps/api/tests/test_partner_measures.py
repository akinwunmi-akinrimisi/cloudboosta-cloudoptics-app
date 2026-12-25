"""The design-partner measures as fixed calculations (PRD v2 stage 3c; ADR-034), no database.

``analytics.activation``: the "connected AWS within 15 minutes" verdict per partner and the
share across partners (the stage 3c exit gate), the median time, and the actions counted from
person-made audit rows. ``analytics.partner_questions``: the six questions, word for word, the
same as the partner kit's (docs/design-partner-kit.md).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from cloudoptics.analytics.activation import (
    ACTION_MEASURES,
    AuditRow,
    ConnectOutcome,
    Event,
    classify_connect,
    connect_gate,
    count_actions,
    median_seconds,
)
from cloudoptics.analytics.partner_questions import QUESTIONS

REPO = Path(__file__).resolve().parents[3]
KIT = REPO / "docs" / "design-partner-kit.md"
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
LATER = T0 + timedelta(days=2)


def start(at: datetime = T0) -> Event:
    return Event(1, at)


def end(after: timedelta) -> Event:
    return Event(2, T0 + after)


# --- One partner ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("after", "status", "seconds"),
    [
        (timedelta(minutes=10), "within", 600),
        (timedelta(seconds=900), "within", 900),
        # Rounded up to the whole second, so the seconds shown and the verdict agree.
        (timedelta(seconds=899, microseconds=1), "within", 900),
        (timedelta(seconds=900, microseconds=1), "later", 901),
        (timedelta(minutes=40), "later", 2400),
        (timedelta(0), "within", 0),
    ],
)
def test_3c_gate_within_is_900_seconds_or_less(after: timedelta, status: str, seconds: int) -> None:
    out = classify_connect(start(), end(after), connected_elsewhere=False, as_of=LATER)
    assert (out.status, out.seconds, out.reason) == (status, seconds, None)
    assert out.start == start() and out.end == end(after)


def test_3c_gate_a_missing_start_is_couldnt_check_never_fast_or_slow() -> None:
    for elsewhere in (False, True):
        out = classify_connect(None, end(timedelta(minutes=1)), elsewhere, LATER)
        assert (out.status, out.reason, out.seconds) == ("couldnt_check", "no_start_record", None)
    out = classify_connect(None, None, False, LATER)
    assert (out.status, out.seconds) == ("couldnt_check", None)


def test_3c_gate_connected_without_a_record_of_when_is_couldnt_check() -> None:
    out = classify_connect(start(), None, connected_elsewhere=True, as_of=LATER)
    assert (out.status, out.reason, out.seconds) == ("couldnt_check", "no_connect_record", None)
    # Even inside the first 15 minutes: it did connect, we just don't know when.
    soon = classify_connect(start(), None, True, T0 + timedelta(minutes=1))
    assert soon.status == "couldnt_check"


def test_3c_gate_not_connected_only_once_the_15_minutes_are_over() -> None:
    edge = classify_connect(start(), None, False, T0 + timedelta(seconds=900))
    assert (edge.status, edge.seconds) == ("too_soon", None)
    over = classify_connect(start(), None, False, T0 + timedelta(seconds=900, microseconds=1))
    assert (over.status, over.seconds, over.reason) == ("not_connected", None, None)


def test_3c_gate_an_end_before_the_start_is_couldnt_check() -> None:
    out = classify_connect(start(), end(-timedelta(seconds=1)), False, LATER)
    assert (out.status, out.reason, out.seconds) == ("couldnt_check", "end_before_start", None)


# --- Across partners --------------------------------------------------------------------------


def outcomes(**n: int) -> list[ConnectOutcome]:
    seconds = {"within": 600, "later": 2400}
    return [
        ConnectOutcome(status, seconds=seconds.get(status))  # type: ignore[arg-type]
        for status, count in n.items()
        for _ in range(count)
    ]


def test_3c_gate_share_counts_only_partners_that_can_be_checked() -> None:
    gate = connect_gate(outcomes(within=3, later=1, not_connected=1, too_soon=2, couldnt_check=4))
    assert (gate.within, gate.later, gate.not_connected) == (3, 1, 1)
    assert (gate.too_soon, gate.couldnt_check) == (2, 4)
    assert gate.share == Decimal("0.6000") and gate.threshold == Decimal("0.60")
    assert gate.met is True
    assert connect_gate(outcomes(within=1, later=1, not_connected=1)).share == Decimal("0.3333")
    assert connect_gate(outcomes(within=1, later=1, not_connected=1)).met is False
    assert connect_gate(outcomes(within=2, later=1)).share == Decimal("0.6667")


def test_3c_gate_met_uses_the_exact_ratio_not_the_rounded_share() -> None:
    # 59,998 of 100,000 rounds to 0.6000 but is below 60%.
    gate = connect_gate(outcomes(within=59_998, not_connected=40_002))
    assert gate.share == Decimal("0.6000") and gate.met is False
    assert connect_gate(outcomes(within=60_000, later=40_000)).met is True


def test_3c_gate_share_is_none_when_nobody_can_be_counted() -> None:
    gate = connect_gate(outcomes(too_soon=1, couldnt_check=3))
    assert (gate.share, gate.met, gate.median_seconds) == (None, None, None)
    assert connect_gate([]).share is None


def test_median_seconds_as_statistics_median_defines_it() -> None:
    assert median_seconds([]) is None
    assert median_seconds([3, 1, 2]) == 2
    assert median_seconds([100, 400, 200, 301]) == 250  # 250.5, half even
    assert median_seconds([1, 2]) == 2  # 1.5, half even
    assert median_seconds([1, 4]) == 2  # 2.5, half even
    # Only partners that connected have a time; couldn't-check partners never count as zero.
    gate = connect_gate(
        [*outcomes(within=1, later=1, not_connected=5), ConnectOutcome("couldnt_check")]
    )
    assert gate.median_seconds == 1500


# --- Actions ----------------------------------------------------------------------------------


def test_3c_3_actions_counted_with_the_rows_behind_them() -> None:
    status = "recommendation.status_changed"
    rows = [
        AuditRow(10, status, "rec-a", "in_progress"),
        AuditRow(11, status, "rec-a", "done"),  # the same recommendation again
        AuditRow(12, status, "rec-b", "assigned"),  # not acting on it yet
        AuditRow(13, status, "rec-b", "done"),
        AuditRow(14, status, "rec-c", "dismissed"),
        AuditRow(15, status, "rec-c", "dismissed"),
        AuditRow(16, "budget.created", None, None),
        AuditRow(9, "budget.created", None, None),
        AuditRow(17, "alert_settings.updated", None, None),
        AuditRow(18, "export.created", None, None),
        AuditRow(19, "report.sent", None, None),
        AuditRow(20, "tenant.updated", None, None),
        AuditRow(21, "budget.updated", None, None),
    ]
    assert count_actions(rows) == {
        "recommendations_acted_on": [10, 13],
        "recommendations_dismissed": [14],
        "budgets_created": [9, 16],
        "alert_settings_changed": [17],
        "exports_made": [18],
        "reports_sent": [19],
    }
    assert count_actions([]) == {m.key: [] for m in ACTION_MEASURES}


# --- The six questions --------------------------------------------------------------------------


def kit_questions() -> dict[int, str]:
    """The numbered list under the kit's "## The six questions" heading."""
    text = KIT.read_text(encoding="utf-8")
    section = text.split("\n## The six questions", 1)[1].split("\n## ", 1)[0]
    return {
        int(m.group(1)): m.group(2).strip()
        for m in re.finditer(r"^(\d+)\. (.+)$", section, flags=re.MULTILINE)
    }


def test_3c_2_the_six_questions_are_numbered_1_to_6_and_match_the_kit_word_for_word() -> None:
    assert sorted(QUESTIONS) == [1, 2, 3, 4, 5, 6]
    assert len(set(QUESTIONS.values())) == 6
    assert kit_questions() == QUESTIONS
    # The kit is for the founder's review before anyone uses it.
    assert "for founder review before use" in KIT.read_text(encoding="utf-8").lower()
