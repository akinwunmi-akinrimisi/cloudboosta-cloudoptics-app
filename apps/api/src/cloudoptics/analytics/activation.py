"""Activation and action measures for design partners (PRD v2 stage 3c; ADR-034).

Fixed calculations over records the app already keeps; nothing here collects anything new.
The routes (``analytics.partners``) read the rows, in each partner workspace's own scope, and
pass them here; every figure carries the ids of the rows behind it (PRD principle 3).

**Connected AWS within 15 minutes** (the stage 3c exit gate, "60% connected within 15 minutes";
the PRD goals table's "Sign-up to first cloud connected", AWS until Phase 7):

- *Start*: when the workspace's first member who is not Cloudoptics staff signed up: that
  person's ``app_user.created_at`` (first by ``membership.created_at``; staff are the
  platform-admin list, ``platform_admin_emails``). A workspace staff made for a customer starts
  when the customer signs up, not when staff made it. A person who signed up long before this
  workspace (for another one) starts early: the measure is about the person's time to connect.
- *End*: the workspace's first successful AWS validation: the earliest ``sync_run`` of kind
  ``connection.validate`` with status ``succeeded`` (the result was healthy or degraded) for one
  of its AWS connections, at its ``finished_at``. ``connectors.service.run_validation`` writes
  it in the same transaction as the funnel's ``connected`` row, but that row is not the end: the
  Google Cloud, Azure and DigitalOcean validations write it too, so it means "a cloud
  connected", not AWS. A cloud admin connecting through a "send to my cloud admin" link ends it
  the same way.
- *Time*: end minus start, rounded **up** to the whole second; "within" is 900 seconds or less.
  Rounding up keeps the shown seconds and the verdict in step (x <= 900 exactly when
  ceil(x) <= 900).
- *Couldn't check* (PRD principle 4), never counted as fast, slow or zero: no start (no member
  who is not staff yet); an AWS connection that is healthy or degraded with no successful AWS
  validation on record (its runs went with deleted data); a first connection lost from the
  record (the funnel's ``connected`` row is earlier than every successful validation still on
  record, so the first connection's runs are gone and it may have been AWS, within the 15
  minutes); or an end before the start (staff connected AWS before the customer signed up). A
  lost first connection decides nothing when it cannot change the outcome: an AWS time on
  record that is within 15 minutes still stands (the lost one being earlier still), and a lost
  connection after the 15 minutes cannot make it within, so what is on record stands (later,
  another cloud or not connected).
- *Connected another cloud*: no AWS connection, but another cloud connected (a successful
  validation on record, or a healthy or degraded connection). Never within; it counts as not
  within in the share unless ``OTHER_CLOUD_IN_SHARE`` is turned off (the founder's call).
- *Too soon to tell*: no AWS connection yet and still inside its first 15 minutes. Not in the
  share, but not known yet: it may still connect within them.
- *Share* = within / (within + later + not connected + another cloud), 4 decimal places, half
  even; ``None`` when no partner can be counted.
- *Verdict*, with the partners not known yet (unknown = couldn't check + too soon to tell;
  total = counted + unknown): **met** only if within >= 60% of the total (true however the
  unknowns turn out); **not met** only if within + unknown < 60% of the total (false however
  they turn out); otherwise **can't tell**. Exact ratios, never the rounded share. The gate's
  other number, at least 8 active partners, is shown beside it, never folded in.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Literal, get_args

from cloudoptics.analytics.funnel import STEPS

#: The exit gate's window and targets (PRD v2 stage 3c; PRD v1 O1).
CONNECT_WINDOW_SECONDS = 900
GATE_THRESHOLD = Decimal("0.60")
PARTNER_TARGET = 8
SHARE_PLACES = Decimal("0.0001")
#: A partner that connected another cloud but not AWS counts as not within (the AWS gate).
#: Founder's call (ADR-034): set to False to leave them out of the share and the verdict.
OTHER_CLOUD_IN_SHARE = True
#: The workspace's funnel steps, in order (``signup_completed`` belongs to a person).
WORKSPACE_STEPS = tuple(s for s in STEPS if s != "signup_completed")

ConnectStatus = Literal[
    "within", "later", "not_connected", "other_cloud", "too_soon", "couldnt_check"
]
#: Why a partner couldn't be checked.
CouldntCheck = Literal[
    "no_start_record", "no_connect_record", "connected_earlier", "end_before_start"
]
GateVerdict = Literal["met", "not_met", "cant_tell"]

_SECOND_US = 1_000_000
_WINDOW = timedelta(seconds=CONNECT_WINDOW_SECONDS)


@dataclass(frozen=True)
class Event:
    """One row a measure starts or ends at: its id (the member's ``app_user`` id for the start,
    a ``sync_run`` id for the end, a ``funnel_event`` id for a step) and when it happened."""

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
    start: Event | None,
    end: Event | None,
    as_of: datetime,
    *,
    connected: Event | None = None,
    first_run_at: datetime | None = None,
    aws_unrecorded: bool = False,
    other_cloud: bool = False,
) -> ConnectOutcome:
    """One partner's verdict for "connected AWS within 15 minutes" (module docstring).

    ``connected``: the funnel's ``connected`` row (any cloud's first validation that worked).
    ``first_run_at``: the earliest successful validation still on record, of any cloud.
    ``aws_unrecorded``: an AWS connection is healthy or degraded, with no successful AWS
    validation on record. ``other_cloud``: another cloud's connection connected."""
    if start is None:
        return ConnectOutcome("couldnt_check", "no_start_record", end=end)
    # The funnel says a cloud connected before any successful validation still on record, and
    # within the 15 minutes: that lost first connection may have been AWS, in time. One after
    # the 15 minutes cannot make it within, so it changes nothing.
    lost_in_time = (
        connected is not None
        and (first_run_at is None or connected.at < first_run_at)
        and connected.at - start.at <= _WINDOW
    )
    if end is not None:
        if end.at < start.at:
            return ConnectOutcome("couldnt_check", "end_before_start", start=start, end=end)
        seconds = _seconds_up(end.at - start.at)
        if seconds <= CONNECT_WINDOW_SECONDS:
            return ConnectOutcome("within", seconds=seconds, start=start, end=end)
        if lost_in_time:
            return ConnectOutcome("couldnt_check", "connected_earlier", start=start, end=end)
        return ConnectOutcome("later", seconds=seconds, start=start, end=end)
    if aws_unrecorded:
        return ConnectOutcome("couldnt_check", "no_connect_record", start=start)
    if lost_in_time:
        return ConnectOutcome("couldnt_check", "connected_earlier", start=start)
    if as_of - start.at <= _WINDOW:
        return ConnectOutcome("too_soon", start=start)
    if other_cloud:
        return ConnectOutcome("other_cloud", start=start)
    return ConnectOutcome("not_connected", start=start)


@dataclass(frozen=True)
class ConnectGate:
    within: int
    later: int
    not_connected: int
    other_cloud: int
    too_soon: int
    couldnt_check: int
    counted: int  # the share's denominator
    share: Decimal | None
    threshold: Decimal
    verdict: GateVerdict
    median_seconds: int | None
    target: int  # the gate's other number: at least this many active partners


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


def gate_verdict(within: int, counted: int, unknown: int) -> GateVerdict:
    """Met, not met, or can't tell, with ``unknown`` partners not known yet (couldn't check or
    too soon to tell)."""
    total = counted + unknown
    if total == 0:
        return "cant_tell"
    if Decimal(within) >= GATE_THRESHOLD * total:
        return "met"
    if Decimal(within + unknown) < GATE_THRESHOLD * total:
        return "not_met"
    return "cant_tell"


def connect_gate(outcomes: Iterable[ConnectOutcome]) -> ConnectGate:
    """The partners' share connected within 15 minutes, its verdict, and how many are not known
    yet (couldn't check, too soon to tell)."""
    found = list(outcomes)
    count = {s: sum(1 for o in found if o.status == s) for s in get_args(ConnectStatus)}
    counted = count["within"] + count["later"] + count["not_connected"]
    if OTHER_CLOUD_IN_SHARE:
        counted += count["other_cloud"]
    share = None
    if counted:
        share = (Decimal(count["within"]) / Decimal(counted)).quantize(
            SHARE_PLACES, rounding=ROUND_HALF_EVEN
        )
    return ConnectGate(
        within=count["within"],
        later=count["later"],
        not_connected=count["not_connected"],
        other_cloud=count["other_cloud"],
        too_soon=count["too_soon"],
        couldnt_check=count["couldnt_check"],
        counted=counted,
        share=share,
        threshold=GATE_THRESHOLD,
        verdict=gate_verdict(count["within"], counted, count["couldnt_check"] + count["too_soon"]),
        median_seconds=median_seconds(
            o.seconds for o in found if o.status in ("within", "later") and o.seconds is not None
        ),
        target=PARTNER_TARGET,
    )


# --- Actions, from the workspace's audit log --------------------------------------------------


@dataclass(frozen=True)
class ActionMeasure:
    """A count of audit rows written by a person in the workspace (``actor_type = 'user'``,
    never a Cloudoptics staff member's account).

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
