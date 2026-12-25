"""The design-partner measures as fixed calculations (PRD v2 stage 3c; ADR-034), no database.

``analytics.activation``: the "connected AWS within 15 minutes" verdict per partner, the share
across partners and the gate's three verdicts (met, not met, can't tell: partners that couldn't
be checked can stop a "met"), the median time, and the actions counted from
person-made audit rows. ``analytics.partner_questions``: the six questions, word for word, the
same as the partner kit's (docs/design-partner-kit.md).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from cloudoptics.analytics import activation
from cloudoptics.analytics.activation import (
    ACTION_MEASURES,
    PARTNER_TARGET,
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
    out = classify_connect(start(), end(after), LATER)
    assert (out.status, out.seconds, out.reason) == (status, seconds, None)
    assert out.start == start() and out.end == end(after)


def test_3c_gate_a_missing_start_is_couldnt_check_never_fast_or_slow() -> None:
    clues = (
        {},
        {"aws_unrecorded": True},
        {"other_cloud": True},
        {"connected": Event(7, T0), "first_run_at": T0},
    )
    for given in clues:
        out = classify_connect(None, end(timedelta(minutes=1)), LATER, **given)  # type: ignore[arg-type]
        assert (out.status, out.reason, out.seconds) == ("couldnt_check", "no_start_record", None)
    out = classify_connect(None, None, LATER)
    assert (out.status, out.seconds) == ("couldnt_check", None)


def test_3c_gate_aws_connected_without_a_record_of_when_is_couldnt_check() -> None:
    out = classify_connect(start(), None, LATER, aws_unrecorded=True)
    assert (out.status, out.reason, out.seconds) == ("couldnt_check", "no_connect_record", None)
    # Even inside the first 15 minutes: it did connect, we just don't know when.
    soon = classify_connect(start(), None, T0 + timedelta(minutes=1), aws_unrecorded=True)
    assert soon.status == "couldnt_check"
    # An AWS connection that works outranks another cloud's.
    both = classify_connect(start(), None, LATER, aws_unrecorded=True, other_cloud=True)
    assert (both.status, both.reason) == ("couldnt_check", "no_connect_record")


def test_3c_gate_not_connected_only_once_the_15_minutes_are_over() -> None:
    edge = classify_connect(start(), None, T0 + timedelta(seconds=900))
    assert (edge.status, edge.seconds) == ("too_soon", None)
    over = classify_connect(start(), None, T0 + timedelta(seconds=900, microseconds=1))
    assert (over.status, over.seconds, over.reason) == ("not_connected", None, None)


def test_3c_gate_an_end_before_the_start_is_couldnt_check() -> None:
    out = classify_connect(start(), end(-timedelta(seconds=1)), LATER)
    assert (out.status, out.reason, out.seconds) == ("couldnt_check", "end_before_start", None)


def test_3c_gate_another_cloud_only_is_its_own_status_and_never_within() -> None:
    """A partner that connected Google Cloud, Azure or DigitalOcean but not AWS."""
    run = T0 + timedelta(minutes=2)
    out = classify_connect(
        start(), None, LATER, connected=Event(7, run), first_run_at=run, other_cloud=True
    )
    assert (out.status, out.reason, out.seconds, out.end) == ("other_cloud", None, None, None)
    # Its 15 minutes are not over yet: AWS may still come.
    soon = classify_connect(
        start(),
        None,
        T0 + timedelta(minutes=5),
        connected=Event(7, run),
        first_run_at=run,
        other_cloud=True,
    )
    assert soon.status == "too_soon"
    # With AWS connected too, the AWS time is the verdict.
    aws = classify_connect(
        start(),
        end(timedelta(minutes=30)),
        LATER,
        connected=Event(7, run),
        first_run_at=run,
        other_cloud=True,
    )
    assert (aws.status, aws.seconds) == ("later", 1800)


def test_3c_gate_a_lost_first_connection_is_couldnt_check_not_later() -> None:
    """The funnel says a cloud first connected before any validation still on record (that
    connection's runs went with its deleted data): the AWS time on record may not be the first."""
    lost = Event(7, T0 + timedelta(minutes=5))
    later = classify_connect(
        start(),
        end(timedelta(minutes=40)),
        LATER,
        connected=lost,
        first_run_at=T0 + timedelta(minutes=40),
    )
    assert (later.status, later.reason, later.seconds) == (
        "couldnt_check",
        "connected_earlier",
        None,
    )
    # Within stays within: the first connection could only have been earlier still.
    within = classify_connect(
        start(),
        end(timedelta(minutes=10)),
        LATER,
        connected=lost,
        first_run_at=T0 + timedelta(minutes=10),
    )
    assert (within.status, within.seconds) == ("within", 600)
    # A first connection after the 15 minutes cannot make it within: still later.
    after = Event(7, T0 + timedelta(minutes=20))
    still = classify_connect(
        start(),
        end(timedelta(minutes=40)),
        LATER,
        connected=after,
        first_run_at=T0 + timedelta(minutes=40),
    )
    assert (still.status, still.seconds) == ("later", 2400)
    # No validation on record at all, or only a later one of another cloud: couldn't check.
    for first_run_at in (None, T0 + timedelta(minutes=40)):
        gone = classify_connect(
            start(), None, LATER, connected=lost, first_run_at=first_run_at, other_cloud=True
        )
        assert (gone.status, gone.reason) == ("couldnt_check", "connected_earlier")
    # Review of #226 round 2 (N5): with no AWS time on record, a lost first connection known to
    # be after the 15 minutes cannot make it within either: the partner is not within, as what
    # is on record now says (another cloud, or not connected), the same as with an AWS time.
    late = Event(7, T0 + timedelta(minutes=20))
    for other_cloud, status in ((False, "not_connected"), (True, "other_cloud")):
        out = classify_connect(
            start(), None, LATER, connected=late, first_run_at=None, other_cloud=other_cloud
        )
        assert (out.status, out.reason, out.seconds) == (status, None, None)
    # At 900 seconds exactly it could have been within: couldn't check, as with an AWS time.
    edge = classify_connect(
        start(), None, LATER, connected=Event(7, T0 + timedelta(seconds=900)), first_run_at=None
    )
    assert (edge.status, edge.reason) == ("couldnt_check", "connected_earlier")
    over = classify_connect(
        start(),
        None,
        LATER,
        connected=Event(7, T0 + timedelta(seconds=900, microseconds=1)),
        first_run_at=None,
    )
    assert over.status == "not_connected"
    # The funnel row and the first run on record at the same moment: nothing was lost.
    kept = classify_connect(
        start(),
        end(timedelta(minutes=40)),
        LATER,
        connected=Event(7, T0 + timedelta(minutes=40)),
        first_run_at=T0 + timedelta(minutes=40),
    )
    assert kept.status == "later"


# --- Across partners --------------------------------------------------------------------------


def outcomes(**n: int) -> list[ConnectOutcome]:
    seconds = {"within": 600, "later": 2400}
    return [
        ConnectOutcome(status, seconds=seconds.get(status))  # type: ignore[arg-type]
        for status, count in n.items()
        for _ in range(count)
    ]


def test_3c_gate_couldnt_check_partners_can_stop_a_met_verdict() -> None:
    """Review of #226: 2 within and 8 couldn't check is not "100%, met"."""
    gate = connect_gate(outcomes(within=2, couldnt_check=8))
    assert (gate.within, gate.couldnt_check, gate.counted) == (2, 8, 2)
    assert gate.share == Decimal("1.0000") and gate.verdict == "cant_tell"
    gate = connect_gate(outcomes(within=3, later=1, not_connected=1, too_soon=2, couldnt_check=4))
    assert (gate.within, gate.later, gate.not_connected) == (3, 1, 1)
    assert (gate.too_soon, gate.couldnt_check, gate.counted) == (2, 4, 5)
    assert gate.share == Decimal("0.6000") and gate.threshold == Decimal("0.60")
    assert gate.verdict == "cant_tell"


@pytest.mark.parametrize(
    ("n", "verdict"),
    [
        # Met only if within >= 60% of (counted + couldn't check): true however the unknowns end.
        ({"within": 6, "later": 4}, "met"),
        ({"within": 6, "later": 3, "couldnt_check": 1}, "met"),
        ({"within": 5, "later": 4, "couldnt_check": 1}, "cant_tell"),
        ({"within": 3, "later": 1, "couldnt_check": 1}, "met"),
        # Not met only if within + couldn't check < 60% of them: false however they end.
        ({"within": 4, "later": 5, "couldnt_check": 1}, "not_met"),
        ({"within": 5, "later": 4, "couldnt_check": 0}, "not_met"),
        ({"within": 1, "later": 1, "not_connected": 1}, "not_met"),
        ({"within": 0, "couldnt_check": 1}, "cant_tell"),
        # Too soon to tell is an unknown as well (review of #226 round 2, S1): 3 within, 2 later
        # and 5 too soon could end 3 of 10; 5 within, 3 later and 1 too soon could end 5 of 9.
        ({"within": 3, "later": 2, "too_soon": 5}, "cant_tell"),
        ({"within": 5, "later": 3, "too_soon": 1}, "cant_tell"),
        ({"within": 6, "later": 3, "too_soon": 1}, "met"),
        ({"within": 1, "later": 5, "too_soon": 1}, "not_met"),
        ({"within": 5, "later": 3, "too_soon": 1, "couldnt_check": 1}, "cant_tell"),
        ({"within": 2, "later": 5, "too_soon": 1, "couldnt_check": 1}, "not_met"),
    ],
)
def test_3c_gate_three_verdicts(n: dict[str, int], verdict: str) -> None:
    assert connect_gate(outcomes(**n)).verdict == verdict


def test_3c_gate_too_soon_partners_are_unknowns_never_left_out() -> None:
    """Review of #226 round 2 (S1): a partner still inside its first 15 minutes may yet connect
    within them, or not: it is not in the share, but the verdict counts it as unknown, as it
    does the partners that couldn't be checked."""
    gate = connect_gate(outcomes(within=3, later=2, too_soon=5))
    assert (gate.counted, gate.too_soon, gate.share) == (5, 5, Decimal("0.6000"))
    assert gate.verdict == "cant_tell"
    # Once they are all known, the same 3 of 5 is met.
    assert connect_gate(outcomes(within=3, later=2)).verdict == "met"


def test_3c_gate_another_cloud_counts_as_not_within() -> None:
    gate = connect_gate(outcomes(within=3, other_cloud=2))
    assert (gate.other_cloud, gate.counted, gate.share, gate.verdict) == (
        2,
        5,
        Decimal("0.6000"),
        "met",
    )
    gate = connect_gate(outcomes(within=3, other_cloud=3))
    assert (gate.counted, gate.share, gate.verdict) == (6, Decimal("0.5000"), "not_met")


def test_3c_gate_another_cloud_is_one_constant_to_leave_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """For the founder: flip ``OTHER_CLOUD_IN_SHARE`` and another-cloud partners leave the share
    (still counted and shown on their own)."""
    assert activation.OTHER_CLOUD_IN_SHARE is True
    monkeypatch.setattr(activation, "OTHER_CLOUD_IN_SHARE", False)
    gate = connect_gate(outcomes(within=3, other_cloud=3))
    assert (gate.other_cloud, gate.counted, gate.share, gate.verdict) == (
        3,
        3,
        Decimal("1.0000"),
        "met",
    )


def test_3c_gate_partner_target_is_its_own_number() -> None:
    """The exit gate's other number (at least 8 active partners) is shown beside the share,
    never folded into its verdict."""
    assert PARTNER_TARGET == 8
    gate = connect_gate(outcomes(within=1))
    assert gate.target == 8 and gate.verdict == "met"


def test_3c_gate_met_uses_the_exact_ratio_not_the_rounded_share() -> None:
    # 59,998 of 100,000 rounds to 0.6000 but is below 60%.
    gate = connect_gate(outcomes(within=59_998, not_connected=40_002))
    assert gate.share == Decimal("0.6000") and gate.verdict == "not_met"
    assert connect_gate(outcomes(within=60_000, later=40_000)).verdict == "met"


def test_3c_gate_share_is_none_when_nobody_can_be_counted() -> None:
    gate = connect_gate(outcomes(too_soon=1, couldnt_check=3))
    assert (gate.share, gate.verdict, gate.median_seconds) == (None, "cant_tell", None)
    empty = connect_gate([])
    assert (empty.share, empty.verdict, empty.counted) == (None, "cant_tell", 0)


def test_median_seconds_as_statistics_median_defines_it() -> None:
    assert median_seconds([]) is None
    assert median_seconds([3, 1, 2]) == 2
    assert median_seconds([100, 400, 200, 301]) == 250  # 250.5, half even
    assert median_seconds([1, 2]) == 2  # 1.5, half even
    assert median_seconds([1, 4]) == 2  # 2.5, half even
    # Only partners that connected AWS have a time; the others never count as zero.
    gate = connect_gate(
        [
            *outcomes(within=1, later=1, not_connected=5, other_cloud=2),
            ConnectOutcome("couldnt_check"),
        ]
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
