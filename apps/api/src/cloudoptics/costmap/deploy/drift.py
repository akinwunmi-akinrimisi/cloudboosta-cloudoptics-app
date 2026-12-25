"""The daily drift check's pure part (ADR-024 §7 as amended by PR 11's fix round 1; plan
Task 37, S5b.9).

**Margin.** m = (C_present - C_alt) / C_present against the report's own basis: C_present is the
monthly cost (P50) of the T-present with every tune move the planner keeps today (as the report
prices it, ``readings``), and C_alt the alternative's effective monthly cost (P50) worked out
against it (``replatform.OptionEval.effective_month_usd``). Both are quantised money (6 places,
half even) before the division; m is then quantised once, half even, to the 5 places
``numeric(8, 5)`` stores, in a local decimal context (28 digits), so the thread's context never
changes it.

**State machine** per (workload, item), ``step``. Thresholds are design parameters, revisited
after the back-test (§7)::

    clear    -> watching  on a day with m >= ENTER (+0.10) and P10 saving > 0
    watching -> crossed   on the WATCH_DAYS-th (7th) consecutive such day
    watching -> clear     on any day that fails
    crossed  -> clear     on the CLEAR_DAYS-th (14th) consecutive day with m <= EXIT (+0.03)

The band between entering (+10%) and leaving (+3%) is the hysteresis, and both edges need a
run of days, so a margin that wanders around one threshold never flaps (the SRE book's
"minimum duration" and the workbook's reset-time advice). ``days_in_state`` is the run that
counts towards the next transition: days in ``clear``; passing days in ``watching``; days at or
below EXIT in ``crossed`` (0 on a day above it). ``since`` is the day the state began (for
``watching``, the day its run began).

**Shown and withdrawal.** ``shown`` is sticky: it turns true when the item is recommended in a
ready report and stays true, while the item is still advised, until it is withdrawn or crosses
again (a crossing takes the day's value). A shown item is withdrawn only after WITHDRAW_DAYS
(14) consecutive days with m <= 0: ``withdraw_days`` counts them and resets on any day that is
not one. Once withdrawn it stays withdrawn (and no longer shown) until the item crosses again,
which reinstates it: the same hysteresis on the way back. The report applies the state at its
boundary (``rank.Boundary``, built by ``boundary``): the incumbent stays recommended until
withdrawn, and an option not shown before is recommended only once crossed; a withdrawal goes
through the review and build-request rules (``deploy_reviews.sync_report``).

**The margin window** (3d-37b, ADR-024 X16 1(d) rounds 5 and 6). Each step also keeps the
item's last ``rank.LONG_WINDOW`` (28) margins, oldest first (``DriftState.margins``); a crossed
item carries them to the report boundary (``Boundary.crossed_margins``) while its last step is
at most ``MAX_GAP_DAYS`` old (``boundary``), where a crossed rival replaces a crossed incumbent
only when its mean over the last 7 beats the incumbent's by ``rank.SWAP_GAP`` and its mean
over the incumbent's last 28 (fewer while the incumbent's window fills) by ``rank.LONG_BAND``.
Seven daily readings are one week, so a weekly traffic cycle has the same mean whichever day
it is read on; 28 are four weeks, so a fortnightly or 4-weekly cycle has too, and a month-end
week moves the long mean too little to swap back. A crossing needs ``WATCH_DAYS`` (7)
consecutive readings, so a newly crossed item always has at least its week. The window
outlives a short gap the workload shared (round 6 verify): a run restart (below) keeps it when
none of the workload's other drift rows was stepped after this item's last step (``others``:
an outage, every option missing the same days), so an outage of a few days doesn't send the
long window back to a week, where a longer cycle flipped the recommendation again while it
refilled. (The days without a reading among a window's 28 readings shift which days they
cover, so they move a 4-weekly cycle's sum by at most their number times its swing: fewer than
0.70 / a of them can't swap a cycle of +a and -a; more still can: the residual in ADR-024 X16
1(d).) A gap only this item had (out of the top three, or unpriceable, while another option
was read: round 6 verify 2) empties it: its readings would be weeks old and cover other days
than the others', so it starts again with the day's margin and, as a rival, waits until it
has the incumbent's span (fail closed). More than ``WINDOW_GAP_DAYS`` (28) days without a step
empty it too, then the window's newest reading is older than a whole window of daily readings
and no longer describes the traffic of the weeks it is compared over; so does the N5 reset of
an item no longer advised (``drift_jobs``). While an item isn't stepped its window is frozen
and the report ignores it (``boundary``), so a kept window is used only once the item is read
again.

**A day without a reading** (no new data since the last step, the gate didn't pass, the present
or the option couldn't be priced, no shared draws, a number that isn't finite) is no step at all:
the state is left as it is, fail closed. Such a day neither counts towards a run nor breaks one;
consecutive means consecutive days with a reading, except that a run restarts when more than
``MAX_GAP_DAYS`` (2) days passed since the last step (``DriftState.updated``): a restart only
resets the counts (the margin window stays across a gap the workload shared, up to
``WINDOW_GAP_DAYS``), it never makes a transition by itself.

Pure (S40) and deterministic (S49): the same contexts give the same readings, since the draws
are the report's own stable streams (X10) and every sort has a total key.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from typing import Any, Literal

from cloudoptics.costmap.deploy.draws import N_DRAWS, SharedDraws
from cloudoptics.costmap.deploy.gate import GateResult
from cloudoptics.costmap.deploy.plan import commitment_days, normalised, shared_for
from cloudoptics.costmap.deploy.rank import LONG_WINDOW, SAVING_NOT_STEADY, Boundary
from cloudoptics.costmap.deploy.replatform import evaluate_replatform, present_cost
from cloudoptics.costmap.deploy.tune import evaluate_tune, tuned_present
from cloudoptics.costmap.deploy.types import DeployContext

__all__ = [
    "CLEAR_DAYS",
    "ENTER",
    "EXIT",
    "MAX_GAP_DAYS",
    "TOP_ALTERNATIVES",
    "WATCH_DAYS",
    "WINDOW_GAP_DAYS",
    "WITHDRAW_DAYS",
    "DriftState",
    "Followed",
    "Reading",
    "State",
    "app_readings",
    "boundary",
    "followed",
    "gone",
    "item_of",
    "margin",
    "not_advised",
    "readings",
    "split_item",
    "step",
]

ENTER = Decimal("0.10")
EXIT = Decimal("0.03")
WATCH_DAYS = 7
CLEAR_DAYS = 14
WITHDRAW_DAYS = 14
#: More days than this since the last step restart a run (module docstring).
MAX_GAP_DAYS = 2
#: More days than this since the last step empty the margin window too: a whole window of daily
#: readings (``rank.LONG_WINDOW``), so its newest reading predates the weeks it would be
#: compared over (module docstring).
WINDOW_GAP_DAYS = LONG_WINDOW
#: The alternatives followed per workload: the latest report's first three (§7 step 3).
TOP_ALTERNATIVES = 3
#: The plan statuses of an option still advised.
ADVISED = ("recommended", "listed")
#: ``map_drift_state.last_margin`` is ``numeric(8, 5)``.
MARGIN_PLACES = Decimal("0.00001")
MARGIN_LIMIT = Decimal("999.99999")

type State = Literal["clear", "watching", "crossed"]


@dataclass(frozen=True)
class DriftState:
    state: State
    days_in_state: int
    last_margin: Decimal
    since: date
    shown: bool
    withdraw_days: int
    #: The day of the last step (``map_drift_state.updated_at``); None: not known.
    updated: date | None = None
    #: The last readings' margins, oldest first, at most ``rank.LONG_WINDOW``; a gap only this
    #: item had, or more than ``WINDOW_GAP_DAYS`` without a step, empty it (module docstring;
    #: ``map_drift_state.margins``).
    margins: tuple[Decimal, ...] = ()

    @property
    def withdrawn(self) -> bool:
        """The shown recommendation was withdrawn (module docstring)."""
        return self.withdraw_days >= WITHDRAW_DAYS


@dataclass(frozen=True)
class Reading:
    """One day's reading of one (workload, item): the margin and the P10 saving's sign, with
    the two monthly costs it came from."""

    workload_id: str
    item_id: str
    margin: Decimal
    p10_saving_positive: bool
    c_present: Decimal
    c_alt: Decimal


def margin(c_present: Decimal, c_alt: Decimal) -> Decimal:
    """(C_present - C_alt) / C_present, quantised once (module docstring). ``ValueError`` when
    C_present is not a positive finite amount or C_alt is not finite: there is no margin, and
    the caller reads the day as one without data."""
    if not (c_present.is_finite() and c_alt.is_finite()) or c_present <= 0:
        raise ValueError("no margin without a positive present cost")
    with localcontext(prec=28, rounding=ROUND_HALF_EVEN):
        m = (c_present - c_alt) / c_present
        m = min(max(m, -MARGIN_LIMIT), MARGIN_LIMIT)
        return m.quantize(MARGIN_PLACES, rounding=ROUND_HALF_EVEN)


def step(
    prev: DriftState | None,
    margin: Decimal,
    p10_saving_positive: bool,
    today: date,
    *,
    shown: bool = False,
    others: Iterable[date] = (),
) -> DriftState:
    """The state after today's reading (module docstring). ``prev`` None is a (workload, item)
    seen for the first time: it starts ``clear`` and today's reading is its first day.
    ``shown``: the item is recommended in the latest ready report (sticky, module docstring).
    ``others``: the days the workload's other drift rows were last stepped, as read before
    today's steps (``drift_jobs``); a run restart keeps the margin window only when none of
    them is later than this item's last step (a gap the workload shared)."""
    if prev is None:
        prev = DriftState("clear", 0, Decimal(0), today, False, 0)
    elif (last := prev.updated) is not None and (gap := (today - last).days) > MAX_GAP_DAYS:
        # The run restarts: today is its first day again, and no transition is due from it.
        # The margin window goes on across a gap the workload shared (no other row stepped
        # since this one) of at most a whole window; else it starts again with today's.
        kept = prev.withdraw_days if prev.withdrawn else 0
        since = today if prev.state == "watching" else prev.since
        shared = all(d <= last for d in others)
        window = prev.margins if shared and gap <= WINDOW_GAP_DAYS else ()
        prev = DriftState(
            prev.state, 0, prev.last_margin, since, prev.shown, kept, prev.updated, window
        )
    window = (*prev.margins, margin)[-LONG_WINDOW:]
    passing = margin >= ENTER and p10_saving_positive
    state: State
    if prev.state == "clear":
        if passing:
            state, days, since = "watching", 1, today
        else:
            state, days, since = "clear", prev.days_in_state + 1, prev.since
    elif prev.state == "watching":
        if not passing:
            state, days, since = "clear", 1, today
        elif prev.days_in_state + 1 >= WATCH_DAYS:
            state, days, since = "crossed", 0, today
        else:
            state, days, since = "watching", prev.days_in_state + 1, prev.since
    elif margin <= EXIT:
        if prev.days_in_state + 1 >= CLEAR_DAYS:
            state, days, since = "clear", 1, today
        else:
            state, days, since = "crossed", prev.days_in_state + 1, prev.since
    else:
        state, days, since = "crossed", 0, prev.since
    if state == "crossed" and prev.state != "crossed":
        # Crossing again reinstates a withdrawn recommendation and takes the day's ``shown``.
        is_shown, withdraw = shown, 0
    elif prev.withdrawn:
        is_shown, withdraw = False, prev.withdraw_days
    else:
        is_shown = prev.shown or shown
        withdraw = prev.withdraw_days + 1 if is_shown and margin <= 0 else 0
    if withdraw >= WITHDRAW_DAYS:
        is_shown = False
    return DriftState(state, days, margin, since, is_shown, withdraw, today, window)


def item_of(option_id: str, variant: str) -> str:
    """The item id (``report.pack.plan_item_id``): the option, with ``/<variant>`` if any."""
    return f"{option_id}/{variant}" if variant else option_id


def split_item(item: str) -> tuple[str, str]:
    """An item id back to (option, variant) (``item_of``)."""
    option, _, variant = item.partition("/")
    return option, variant


@dataclass(frozen=True)
class Followed:
    """What a stored plan says about its re-platform options (``followed``)."""

    #: Workload -> the first ``TOP_ALTERNATIVES`` advised (option, variant) pairs.
    pairs: dict[str, list[tuple[str, str]]]
    #: Workload -> its recommended item ids.
    recommended: dict[str, set[str]]
    #: Workload -> every advised (option, variant).
    advised: dict[str, set[tuple[str, str]]]
    #: (workload, item) -> the saving's P50 a month as the plan stored it, when it has one.
    saving_p50: dict[tuple[str, str], Decimal]


def followed(plan: Mapping[str, Any]) -> Followed:
    """The items a stored plan (``plan.canonical``) gives the drift check to follow: advised
    means recommended or listed, and the plan's options are already in ``rank.order``'s order
    (recommended first, then by P50 saving), so the first three are the top three. An option
    waiting for its saving to hold (``rank.SAVING_NOT_STEADY``) is followed too, wherever it
    stands: only its crossing can make it recommended."""
    out = Followed({}, {}, {}, {})
    for wp in plan.get("workloads", []):
        wid = str(wp["workload_id"])
        for o in wp.get("options", []):
            if o.get("status") not in ADVISED:
                continue
            pair = (str(o["option_id"]), str(o.get("variant") or ""))
            seen = out.advised.setdefault(wid, set())
            if pair in seen:
                continue  # two moves may reach one option: the first is kept
            seen.add(pair)
            item = item_of(*pair)
            if o["status"] == "recommended":
                out.recommended.setdefault(wid, set()).add(item)
            p50 = (o.get("saving") or {}).get("p50")
            if p50 is not None:
                out.saving_p50[(wid, item)] = Decimal(str(p50))
            pairs = out.pairs.setdefault(wid, [])
            if len(pairs) < TOP_ALTERNATIVES or o.get("reason_key") == SAVING_NOT_STEADY:
                pairs.append(pair)
    return out


def boundary(
    previous: Mapping[str, Any] | None,
    rows: Iterable[tuple[str, str, DriftState]],
    *,
    today: date,
) -> Boundary:
    """The report boundary (``rank.Boundary``) from the latest ready report whose gate passed
    (``plan.canonical``; ``deploy_jobs.PREVIOUS_PLAN``, S8) and the drift state's rows
    ((workload, item, state)). A workload is ``seen`` when that report advised on it with the
    gate passed (it had re-platform options), or when the drift check has a row for it; a
    crossed item carries its margin window (``crossed_margins``) only when it was stepped at
    most ``MAX_GAP_DAYS`` before ``today`` (the report's UTC day): an older window is frozen (the
    item left the drift check's list, or its readings stopped), so the item can't replace an
    incumbent on it, nor keep one on it (fail closed: without a window on either side the
    incumbent stays). Its next step restarts the run and makes the window current again: the
    old readings and the new one when the gap was the workload's (an outage) and at most
    ``WINDOW_GAP_DAYS``, else the new one alone (``step``); as a rival it then waits until it
    has as many readings as the incumbent's span (``rank._overtakes``)."""
    held: set[tuple[str, str, str]] = set()
    seen: set[str] = set()
    plan = previous or {}
    passed = (plan.get("gate") or {}).get("status") == "pass"
    for wp in plan.get("workloads", []):
        wid = str(wp["workload_id"])
        options = wp.get("options") or []
        if passed and options:
            seen.add(wid)
        for o in options:
            if o.get("status") == "recommended":
                held.add((wid, str(o["option_id"]), str(o.get("variant") or "")))
    shown: set[tuple[str, str, str]] = set()
    crossed: set[tuple[str, str, str]] = set()
    margins: dict[tuple[str, str, str], tuple[Decimal, ...]] = {}
    withdrawn: set[tuple[str, str, str]] = set()
    for wid, item, s in rows:
        key = (wid, *split_item(item))
        seen.add(wid)
        if s.withdrawn:
            withdrawn.add(key)
            continue
        if s.shown:
            shown.add(key)
        if s.state == "crossed":
            crossed.add(key)
            if s.updated is not None and (today - s.updated).days <= MAX_GAP_DAYS:
                margins[key] = s.margins
    return Boundary(
        frozenset(held),
        frozenset(shown),
        frozenset(crossed),
        frozenset(withdrawn),
        frozenset(seen),
        margins,
    )


def gone(
    plans: Iterable[Mapping[str, Any]],
    rows: Iterable[tuple[str, str]],
    options: Collection[str],
) -> list[tuple[str, str]]:
    """The rows ((workload, item)) whose item is really gone, so a returning id can't inherit
    its state: its option is no longer in the catalogue (``options``); or, by 25b's rule
    against the latest ready plans of the connection's applications, its workload is in none
    of them (regrouped or removed) or the workload's plan no longer holds the option and
    variant, whatever its status. A paused workload (its plan has a ``reason_key``: no options
    this run) says nothing about its items. With no plan at all only the catalogue is checked.
    Every other row stays: advised, withdrawn, or blocked for now."""
    known: set[str] = set()
    paused: set[str] = set()
    held: dict[str, set[str]] = {}
    for plan in plans:
        for wp in plan.get("workloads", []):
            wid = str(wp["workload_id"])
            known.add(wid)
            if wp.get("reason_key") is not None:
                paused.add(wid)
                continue
            mine = held.setdefault(wid, set())
            for o in wp.get("options") or []:
                mine.add(item_of(str(o["option_id"]), str(o.get("variant") or "")))
    out: list[tuple[str, str]] = []
    for wid, item in rows:
        if split_item(item)[0] not in options:
            out.append((wid, item))
        elif not known or wid in paused:
            continue
        elif wid not in known or item not in held.get(wid, set()):
            out.append((wid, item))
    return out


def not_advised(
    plans: Iterable[Mapping[str, Any]], rows: Iterable[tuple[str, str]]
) -> list[tuple[str, str]]:
    """The rows ((workload, item)) whose item the latest ready plans still hold but no longer
    advise (blocked, couldn't price, couldn't check), N5: they lose ``shown`` and their run, so
    when the option is advised again it is new and has to cross before it is recommended. A
    workload's option reached by two moves is advised when either advises it; a paused
    workload says nothing; a workload in no plan is ``gone``'s."""
    present: dict[str, set[str]] = {}
    advised: dict[str, set[str]] = {}
    for plan in plans:
        for wp in plan.get("workloads", []):
            if wp.get("reason_key") is not None:
                continue
            wid = str(wp["workload_id"])
            for o in wp.get("options") or []:
                item = item_of(str(o["option_id"]), str(o.get("variant") or ""))
                present.setdefault(wid, set()).add(item)
                if o.get("status") in ADVISED:
                    advised.setdefault(wid, set()).add(item)
    return [
        (wid, item)
        for wid, item in rows
        if item in present.get(wid, set()) and item not in advised.get(wid, set())
    ]


def readings(
    ctx: DeployContext,
    gate: GateResult,
    targets: Collection[tuple[str, str]],
    *,
    running: bool = True,
    n: int = N_DRAWS,
) -> list[Reading]:
    """Today's readings of one workload's ``targets`` ((option, variant) pairs), against the
    report's own basis: the T-present with every tune move the planner keeps today, and the
    report's draws (``plan.shared_for``, stable seeds), so on the same data the numbers are the
    ones a report works out (§7). A gate that didn't pass gives no reading (S43: no number is
    advice then). A target that isn't a priced ``listed`` option today gives no reading; nor
    does any target when the present can't be priced, or with no hourly history to draw from
    (the draws would read it as no traffic: fail closed)."""
    if not targets or gate.status != "pass" or (ctx.history is None and not ctx.demand_h):
        return []
    ctx = normalised(ctx)
    shared = shared_for(ctx, gate, running=running, n=n)
    if not isinstance(shared, SharedDraws):
        return []
    draws_n = shared.months.shape[0]
    tune = evaluate_tune(ctx, shared, gate=gate)
    tuned = tuned_present(ctx, tune, n=draws_n)
    today, days = ctx.rates.today, commitment_days(ctx)
    c_present = present_cost(ctx, tuned, gate, shared, today=today, days=days)
    if c_present is None:
        return []
    evals = evaluate_replatform(
        ctx,
        tuned,
        gate,
        shared,
        deadline=float("-inf"),  # no break-even: the margin needs none
        today=today,
        days=days,
        only=frozenset(targets),
    )
    out: list[Reading] = []
    for e in evals:
        # ``evaluate_replatform`` gives priced options ``listed``; ranking is the report's.
        if e.status != "listed" or e.saving is None or e.effective_month_usd is None:
            continue
        try:
            m = margin(c_present, e.effective_month_usd)
        except ValueError:
            continue
        item = item_of(e.option_id, e.variant)
        alt = e.effective_month_usd
        out.append(Reading(e.workload_id, item, m, e.saving.p10 > 0, c_present, alt))
    # One reading per item: two moves may reach the same option (the first in move order).
    seen: set[str] = set()
    unique = []
    for r in out:
        if r.item_id not in seen:
            seen.add(r.item_id)
            unique.append(r)
    return sorted(unique, key=lambda r: r.item_id)


def app_readings(
    contexts: Sequence[DeployContext],
    gate: GateResult,
    targets: Mapping[str, Collection[tuple[str, str]]],
    *,
    running: bool = True,
    n: int = N_DRAWS,
    stop_at: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    errors: dict[str, str] | None = None,
) -> tuple[dict[str, list[Reading]], bool]:
    """``readings`` for each workload with targets, in workload order, and whether the job's
    time ran out (``stop_at`` on ``clock``, S50): the workloads not reached then have no
    reading today, which leaves their states as they are. A workload whose numbers can't be
    worked out (``ValueError``, or an ``ArithmeticError`` such as a non-finite amount) has no
    reading either, and its exception's type name goes into ``errors`` (workload -> type, never
    the message); the others are read."""
    out: dict[str, list[Reading]] = {}
    for ctx in sorted(contexts, key=lambda c: c.workload.workload_id):
        wid = ctx.workload.workload_id
        if wid not in targets:
            continue
        if stop_at is not None and clock() >= stop_at:
            return out, True
        try:
            out[wid] = readings(ctx, gate, targets[wid], running=running, n=n)
        except (ValueError, ArithmeticError) as exc:
            out[wid] = []
            if errors is not None:
                errors[wid] = type(exc).__name__
    return out, False
