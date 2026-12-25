"""Activation and action measures for design partners (PRD v2 stage 3c; ADR-034).

Fixed calculations over records the app already keeps; nothing here collects anything new.
The routes (``analytics.partners``) read the rows, in each partner workspace's own scope, and
pass them here; every figure carries the ids of the rows behind it (PRD principle 3).

**Connected within 15 minutes** (the stage 3c exit gate, "60% connected within 15 minutes"):

- *Start*: the workspace's ``workspace_created`` funnel row, written in the same transaction
  that creates the workspace (``POST /v1/tenants``). Creating the workspace is the last step of a
  company's sign-up; a person's own first sign-in (``signup_completed``) is not used, because an
  invited member's sign-in, or a person's first workspace, can be weeks before this company's.
- *End*: the workspace's first successful AWS validation: the earliest ``sync_run`` of kind
  ``connection.validate`` with status ``succeeded`` (the result was healthy or degraded) for one
  of its AWS connections, at its ``finished_at``. ``connectors.service.run_validation`` writes
  it in the same transaction as the funnel's ``connected`` row, but that row is not used: the
  Google Cloud, Azure and DigitalOcean validations write it too, so it means "a cloud
  connected", not AWS. A cloud admin connecting through a "send to my cloud admin" link ends it
  the same way.
- *Time*: end minus start, rounded **up** to the whole second; "within" is 900 seconds or less.
  Rounding up keeps the shown seconds and the verdict in step (x <= 900 exactly when
  ceil(x) <= 900).
- *Couldn't check* (PRD principle 4), never counted as fast, slow or zero: no start row (the
  workspace is older than the funnel, migration 0038, or the row was not written); no AWS
  validation on record while something says a cloud did connect (the funnel's ``connected``
  row, or an AWS connection that is healthy or degraded), for example after a connection's
  data was deleted; or an end before the start.
- *Too soon to tell*: not connected yet and still inside its first 15 minutes.
- *Share* = within / (within + later + not connected), 4 decimal places, half even; ``None``
  when no partner can be counted. ``met`` compares the exact ratio with 0.60, not the rounded
  share.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Literal, get_args

from cloudoptics.analytics.funnel import STEPS

#: The exit gate's window and target (PRD v2 stage 3c; PRD v1 O1).
CONNECT_WINDOW_SECONDS = 900
GATE_THRESHOLD = Decimal("0.60")
SHARE_PLACES = Decimal("0.0001")
#: The workspace's funnel steps, in order (``signup_completed`` belongs to a person).
WORKSPACE_STEPS = tuple(s for s in STEPS if s != "signup_completed")

ConnectStatus = Literal["within", "later", "not_connected", "too_soon", "couldnt_check"]
#: Why a partner couldn't be checked.
CouldntCheck = Literal["no_start_record", "no_connect_record", "end_before_start"]

_SECOND_US = 1_000_000


@dataclass(frozen=True)
class Event:
    """One row a measure starts or ends at: its id (a ``funnel_event`` id, or a ``sync_run``
    id for the end) and when it happened."""

    id: int | str
    at: datetime


@dataclass(frozen=True)
class ConnectOutcome:
    status: ConnectStatus
    reason: CouldntCheck | None = None
    seconds: int | None = None
    start: Event | None = None
    end: Event | None = None


def _seconds_up(elapsed: timedelta) -> int:
    """A non-negative duration in whole seconds, rounded up (exact: microsecond integers)."""
    micro = elapsed // timedelta(microseconds=1)
    return -(-micro // _SECOND_US)


def classify_connect(
    start: Event | None, end: Event | None, connected_elsewhere: bool, as_of: datetime
) -> ConnectOutcome:
    """One partner's verdict for "connected AWS within 15 minutes" (module docstring).

    ``connected_elsewhere``: something says a cloud did connect (the funnel's ``connected`` row,
    or an AWS connection that is healthy or degraded) though no AWS validation is on record."""
    if start is None:
        return ConnectOutcome("couldnt_check", "no_start_record", end=end)
    if end is None:
        if connected_elsewhere:
            return ConnectOutcome("couldnt_check", "no_connect_record", start=start)
        if as_of - start.at <= timedelta(seconds=CONNECT_WINDOW_SECONDS):
            return ConnectOutcome("too_soon", start=start)
        return ConnectOutcome("not_connected", start=start)
    if end.at < start.at:
        return ConnectOutcome("couldnt_check", "end_before_start", start=start, end=end)
    seconds = _seconds_up(end.at - start.at)
    status: ConnectStatus = "within" if seconds <= CONNECT_WINDOW_SECONDS else "later"
    return ConnectOutcome(status, seconds=seconds, start=start, end=end)


@dataclass(frozen=True)
class ConnectGate:
    within: int
    later: int
    not_connected: int
    too_soon: int
    couldnt_check: int
    share: Decimal | None
    threshold: Decimal
    met: bool | None
    median_seconds: int | None


def median_seconds(values: Iterable[int]) -> int | None:
    """The median, as ``statistics.median`` defines it (the mean of the two middle values when
    there is an even number), in whole seconds, half even; ``None`` for no values."""
    ordered = sorted(values)
    if not ordered:
        return None
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    pair = Decimal(ordered[mid - 1] + ordered[mid]) / 2
    return int(pair.quantize(Decimal(1), rounding=ROUND_HALF_EVEN))


def connect_gate(outcomes: Iterable[ConnectOutcome]) -> ConnectGate:
    """The partners' share connected within 15 minutes, and how many couldn't be counted."""
    found = list(outcomes)
    count = {s: sum(1 for o in found if o.status == s) for s in get_args(ConnectStatus)}
    counted = count["within"] + count["later"] + count["not_connected"]
    share = met = None
    if counted:
        share = (Decimal(count["within"]) / Decimal(counted)).quantize(
            SHARE_PLACES, rounding=ROUND_HALF_EVEN
        )
        met = Decimal(count["within"]) >= GATE_THRESHOLD * counted
    return ConnectGate(
        within=count["within"],
        later=count["later"],
        not_connected=count["not_connected"],
        too_soon=count["too_soon"],
        couldnt_check=count["couldnt_check"],
        share=share,
        threshold=GATE_THRESHOLD,
        met=met,
        median_seconds=median_seconds(
            o.seconds for o in found if o.status in ("within", "later") and o.seconds is not None
        ),
    )


# --- Actions, from the workspace's audit log --------------------------------------------------


@dataclass(frozen=True)
class ActionMeasure:
    """A count of audit rows written by a person in the workspace (``actor_type = 'user'``).

    ``statuses`` keeps only rows whose ``after.status`` is one of them; ``distinct`` counts each
    target once, by its first such row."""

    key: str
    action: str
    statuses: tuple[str, ...] | None = None
    distinct: bool = False


#: The actions counted, in the order shown. Recommendations "acted on" were moved by a person to
#: in progress or done; each recommendation counts once.
ACTION_MEASURES: tuple[ActionMeasure, ...] = (
    ActionMeasure(
        "recommendations_acted_on",
        "recommendation.status_changed",
        statuses=("in_progress", "done"),
        distinct=True,
    ),
    ActionMeasure(
        "recommendations_dismissed",
        "recommendation.status_changed",
        statuses=("dismissed",),
        distinct=True,
    ),
    ActionMeasure("budgets_created", "budget.created"),
    ActionMeasure("alert_settings_changed", "alert_settings.updated"),
    ActionMeasure("exports_made", "export.created"),
    ActionMeasure("reports_sent", "report.sent"),
)
#: The audit actions read (a bound parameter of the query, never formatted into it).
COUNTED_ACTIONS = tuple(sorted({m.action for m in ACTION_MEASURES}))


@dataclass(frozen=True)
class AuditRow:
    """One person-made audit row: its id, action, target and ``after.status`` (nothing else
    of ``after`` is read: a dismissal's reason is free text)."""

    id: int
    action: str
    target_id: str | None
    status: str | None


def count_actions(rows: Iterable[AuditRow]) -> dict[str, list[int]]:
    """For each measure, the ids of the audit rows behind it, oldest first: the count is the
    list's length."""
    out: dict[str, list[int]] = {m.key: [] for m in ACTION_MEASURES}
    seen: dict[str, set[str]] = {m.key: set() for m in ACTION_MEASURES}
    for row in sorted(rows, key=lambda r: r.id):
        for m in ACTION_MEASURES:
            if row.action != m.action:
                continue
            if m.statuses is not None and row.status not in m.statuses:
                continue
            if m.distinct and row.target_id is not None:
                if row.target_id in seen[m.key]:
                    continue
                seen[m.key].add(row.target_id)
            out[m.key].append(row.id)
    return out
