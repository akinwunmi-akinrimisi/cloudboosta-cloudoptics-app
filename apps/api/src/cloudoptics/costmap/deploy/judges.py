"""Judges (a), (b) and (c) of the acceptance page (ADR-024 §8; plan Task 38). Pure (S40).

**(a) Price the present** (``judge_a``). Each confirmed application's newest gate (Task 14):
judged when the gate is ``pass`` or ``fail`` (it needs ≥ 80% of the application's billed list
cost modelled, X18), within when |ε| ≤ 5%. Passed only when ≥ 90% of judged applications are
within, ≥ 70% of confirmed applications are judged, and ≥ 20 are judged; below 20 it is always
"not yet passed". With ≥ 20 judged and fewer than 90% within it has failed, whatever the share
judged; with ≥ 90% within but fewer than 70% judged it is not yet passed (the hard cases may be
the ones left out).

**(b) Back-test** (``backtest``; reported, never a gate). For a workload with ≥ 12 whole months
of tier H: ``fit`` gets months 1-9 only and returns the present's model and, when the report
chose one, the option's. Both price months 7-9 (as the report would have at month 9) and months
10-12. Reported: the present's out-of-sample error against the bill of months 10-12, the
option's model-on-model drift (it was never billed: this measures traffic change, not price
truth), whether the saving still has the same sign, and how many billed months fell inside the
present's P10-P90. A month of 10-12 is compared only when it was billed for the workload's gated
drivers and its bill lines are the ones the model prices (#180 review I2: the job maps lines
through today's snapshot, so a month in which an instance was replaced or added is
``not_comparable``); the present is priced on the compared months only.

The band (#180 review M4): a month's middle (P50) must price, or the workload is
``couldnt_price``. A month has a band only when both edges priced and they differ: a zero-width
band (no calibration, so P10 = P50 = P90) or an edge that couldn't be modelled leaves the month
in the error but out of the band coverage, which is None when no month has a band.

**(c) Compute Optimizer cross-check** (``compare_co``; reported). DC33, read 22 Dec 2026:

- Opt-in: "When you first open the AWS Compute Optimizer console, you must opt in with the
  account that you're signed in with. You must opt in or out before you can use the service."
  The recommendation calls answer ``OptInRequiredException`` "The account is not opted in to
  AWS Compute Optimizer." (https://docs.aws.amazon.com/compute-optimizer/latest/ug/getting-started.html;
  the API reference pages of GetEC2InstanceRecommendations and the others.) ``GetEnrollmentStatus``
  ``status`` is "Active | Inactive | Pending | Failed"
  (https://docs.aws.amazon.com/compute-optimizer/latest/APIReference/API_GetEnrollmentStatus.html).
- Coverage (https://docs.aws.amazon.com/compute-optimizer/latest/ug/requirements.html):
  "Amazon EC2 instances and EC2 Auto Scaling groups both require at least 30 hours of CloudWatch
  metric data in the past 14 days." ECS on Fargate: "at least 24 hours of CloudWatch and Amazon
  ECS utilization metrics in the past 14 days", "No step scaling policy is attached", "No target
  scaling policy is attached to CPU and memory." Lambda: "The configured memory is less than or
  equal to 1,792 MB" and "The functions were invoked at least 50 times in the last 14 days";
  "Functions that don't meet these requirements are given a finding of Unavailable."

Direction (#180 re-review 4, decided 22 Dec 2026, ADR-024 §8): Compute Optimizer's finding
gives ``down`` (over-provisioned), ``up`` (under-provisioned), ``keep`` or ``unavailable``. Ours
is the capacity direction of what we recommend with a positive likely saving: each move has one
(``MOVE_CAPACITY``: ``down``, ``up`` or ``none``), and another option or a re-platform is
``none`` (it changes the price or the platform, not the size). With nothing recommended that
saves, we make no sizing claim. ``down``/``down`` and ``up``/``up`` agree, as do ``none`` or no
claim against ``keep``.

Every disagreement gets exactly one reason, tried in this order:

1. ``co_excluded``: no answer for the resource, ``Unavailable``, or our facts put it outside the
   rules above (``CoFacts.covered`` False);
2. ``memory_blind``: memory was seen on one side only: it sized on memory we couldn't read, or
   it downsized without a memory metric where we read one (both blind is no difference);
3. ``sampling``: it says under-provisioned and its five-minute maximum CPU is ≥ 20% above our
   highest hourly mean;
4. ``lookback``: our 28-day window and its 14 days saw traffic ≥ 10% apart;
5. ``unexplained``: our capacity direction opposes its (we cut, it says under-provisioned, or
   the reverse) and none of the checks above explains it. The target is none;
6. ``scaling_policy``: our move changes the scaling policy or the floor (M13-M16, M18, M20)
   and it keeps the size: it judges the configuration, not the policy;
7. ``objective``: it sizes, we price: our capacity direction is ``none`` (a pricing move,
   ``PRICING_MOVES``: Spot, Graviton, provisioned concurrency, EKS support, Aurora storage;
   another option; a re-platform);
8. ``no_claim``: we recommend nothing that saves for it, so we make no sizing claim to compare
   (counted apart, never folded into ``objective`` or ``unexplained``);
9. ``unexplained``: anything left.

A check whose facts are missing can't fire (``unchecked`` names them, so the job counts them
apart instead of folding them into ``objective`` or ``unexplained``).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal
from types import MappingProxyType
from typing import Literal, Protocol

from cloudoptics.costmap.deploy.gate import EPS_MAX, GateResult
from cloudoptics.costmap.deploy.tune import MoveEval
from cloudoptics.costmap.deploy.types import Range

MIN_JUDGED = 20
JUDGED_SHARE_MIN = Decimal("0.70")
WITHIN_SHARE_MIN = Decimal("0.90")
SHARE = Decimal("0.000001")

JudgeStatus = Literal["passed", "not_yet_passed", "failed"]


@dataclass(frozen=True)
class JudgeA:
    confirmed: int
    judged: int
    within: int
    status: JudgeStatus


def judge_a_counts(confirmed: int, judged: int, within: int) -> JudgeA:
    """Judge (a) from counts (the staff page sums them over every connection's newest run)."""
    status: JudgeStatus = "not_yet_passed"
    if judged >= MIN_JUDGED:
        if Decimal(within) < WITHIN_SHARE_MIN * judged:
            status = "failed"
        elif Decimal(judged) >= JUDGED_SHARE_MIN * confirmed:
            status = "passed"
    return JudgeA(confirmed, judged, within, status)


def judge_a(gates: Sequence[GateResult]) -> JudgeA:
    """One gate per confirmed application (``not_judged`` for one without a report)."""
    judged = [g for g in gates if g.status in ("pass", "fail")]
    within = sum(1 for g in judged if g.eps is not None and abs(g.eps) <= EPS_MAX)
    return judge_a_counts(len(gates), len(judged), within)


# --- (b) the back-test ---------------------------------------------------------------------

BACKTEST_MONTHS = 12
FIT_MONTHS = 9


@dataclass(frozen=True)
class Priced:
    """A month priced by a model: its P50 and, when there is one, its (P10, P90) band."""

    p50: Decimal
    band: tuple[Decimal, Decimal] | None = None


def priced_of(x: Range | Priced) -> Priced:
    """A ``Range`` of zero width is no band (module docstring)."""
    if isinstance(x, Priced):
        return x
    return Priced(x.p50, None if x.p10 == x.p90 else (x.p10, x.p90))


#: (month number 1-12, that month's hourly demand) -> its priced P50 and band in USD, or None
#: when its P50 couldn't be priced.
Model = Callable[[int, list[float | None]], Range | Priced | None]
#: Months 1-9 of hourly demand -> the present's model and the chosen option's (or None).
Fit = Callable[[list[float | None]], tuple[Model, Model | None]]

BacktestStatus = Literal[
    "reported", "not_enough_history", "not_billed", "not_comparable", "couldnt_price"
]


@dataclass(frozen=True)
class BacktestResult:
    """Reported only (S43 is judge (a)'s; this never gates anything)."""

    status: BacktestStatus
    present_error: Decimal | None = None
    option_drift: Decimal | None = None
    still_holds: bool | None = None
    band_coverage: Decimal | None = None
    months_billed: int = 0
    months_in_band: int = 0
    #: Billed months with a band (the denominator of ``band_coverage``).
    months_banded: int = 0


def _share(x: Decimal) -> Decimal:
    return x.quantize(SHARE, rounding=ROUND_HALF_EVEN)


def backtest(
    series_h: Sequence[float | None],
    *,
    month_hours: Sequence[int],
    fit: Fit,
    billed: Sequence[Decimal | None],
    comparable: Sequence[bool] | None = None,
) -> BacktestResult:
    """``series_h``: hourly demand of the last 12 whole months (``month_hours`` long each);
    ``billed``: the billed list cost of months 10-12 (None where there is none);
    ``comparable``: whether each of months 10-12 can be compared at all (#180 review I2: the
    bill's resources of that month are the ones the model prices). A month not billed or not
    comparable is left out of the error; the present is priced only on the months compared.
    With none compared it is ``not_comparable`` when any month was not comparable, else
    ``not_billed``."""
    if len(month_hours) < BACKTEST_MONTHS:
        return BacktestResult("not_enough_history")
    months = list(month_hours[-BACKTEST_MONTHS:])
    if sum(months) != len(series_h):
        raise ValueError("series_h must cover the 12 months exactly")
    if len(billed) != BACKTEST_MONTHS - FIT_MONTHS:
        raise ValueError("billed has one figure per month 10-12")
    ok = list(comparable) if comparable is not None else [True] * len(billed)
    if len(ok) != len(billed):
        raise ValueError("comparable has one flag per month 10-12")
    bounds: list[tuple[int, int]] = []
    at = 0
    for hours in months:
        bounds.append((at, at + hours))
        at += hours

    def slice_of(month: int) -> list[float | None]:
        lo, hi = bounds[month - 1]
        return list(series_h[lo:hi])

    present, option = fit(list(series_h[: bounds[FIT_MONTHS - 1][1]]))

    def priced(model: Model, wanted: range) -> list[Priced] | None:
        out = []
        for m in wanted:
            got = model(m, slice_of(m))
            if got is None:
                return None
            out.append(priced_of(got))
        return out

    before, after = range(7, FIT_MONTHS + 1), range(FIT_MONTHS + 1, BACKTEST_MONTHS + 1)
    compared = [m for m, b, c in zip(after, billed, ok, strict=True) if b is not None and c]
    pairs: list[tuple[Priced, Decimal]] = []
    for m in compared:
        p_compared = priced(present, range(m, m + 1))
        if p_compared is None:
            return BacktestResult("couldnt_price")
        b = billed[m - FIT_MONTHS - 1]
        assert b is not None  # compared
        pairs.append((p_compared[0], b))
    error = coverage = None
    in_band = 0
    banded = [(p.band, b) for p, b in pairs if p.band is not None]
    if pairs:
        actual = sum((b for _, b in pairs), Decimal(0))
        predicted = sum((p.p50 for p, _ in pairs), Decimal(0))
        error = _share((predicted - actual) / actual) if actual else None
    if banded:
        in_band = sum(1 for (lo, hi), b in banded if lo <= b <= hi)
        coverage = _share(Decimal(in_band) / len(banded))
    drift = holds = None
    if option is not None:
        o_before, o_after = priced(option, before), priced(option, after)
        p_before, p_after = priced(present, before), priced(present, after)
        if (
            o_before is not None
            and o_after is not None
            and p_before is not None
            and p_after is not None
        ):
            ob = sum((r.p50 for r in o_before), Decimal(0))
            oa = sum((r.p50 for r in o_after), Decimal(0))
            drift = _share((oa - ob) / ob) if ob else None
            saving_then = sum((r.p50 for r in p_before), Decimal(0)) - ob
            saving_now = sum((r.p50 for r in p_after), Decimal(0)) - oa
            holds = (saving_then > 0) == (saving_now > 0)
    status: BacktestStatus = "reported"
    if not pairs:
        status = "not_billed" if all(ok) else "not_comparable"
    return BacktestResult(
        status,
        present_error=error,
        option_drift=drift,
        still_holds=holds,
        band_coverage=coverage,
        months_billed=len(pairs),
        months_in_band=in_band,
        months_banded=len(banded),
    )


# --- (c) Compute Optimizer -----------------------------------------------------------------

CoReason = Literal[
    "lookback",
    "sampling",
    "objective",
    "memory_blind",
    "co_excluded",
    "scaling_policy",
    "no_claim",
    "unexplained",
]
CO_REASONS: tuple[CoReason, ...] = (
    "lookback",
    "sampling",
    "objective",
    "memory_blind",
    "co_excluded",
    "scaling_policy",
    "no_claim",
    "unexplained",
)
CoKind = Literal["ec2", "asg", "ecs", "lambda"]
CoDirection = Literal["down", "up", "keep", "unavailable"]

#: Moves that change the scaling policy or the floor (M13-M16, M18, M20).
SCALING_MOVES = frozenset({"M13", "M14", "M15", "M16", "M18", "M20"})
#: Moves whose saving is a price, not a size (ADR-024 §5): M17 Spot above an On-Demand base,
#: M19 Graviton, M21 Lambda provisioned concurrency, M22 leave EKS extended support, M23 Aurora
#: Standard or I/O-Optimized storage.
PRICING_MOVES = frozenset({"M17", "M19", "M21", "M22", "M23"})
Capacity = Literal["down", "up", "none"]
#: Which way each move changes capacity when recommended with a saving (#180 re-review 4; a
#: test pins one entry per move of the catalogue). Scaling moves cut the capacity held: target
#: tracking (M13) and a schedule (M14) scale in off-peak, a warm pool (M16) replaces a high
#: floor, M18 and M20 lower the floor. Predictive scaling (M15) is down too: its saving is the
#: floor lowered to the M18 level once the forecast tracks load (m15.yaml ``saving``; round 4
#: N5). Pricing moves and re-platforms (M24 onwards) change the price or the platform, not the
#: size.
MOVE_CAPACITY: Mapping[str, Capacity] = MappingProxyType(
    {
        "M13": "down",
        "M14": "down",
        "M15": "down",
        "M16": "down",
        "M17": "none",
        "M18": "down",
        "M19": "none",
        "M20": "down",
        "M21": "none",
        "M22": "none",
        "M23": "none",
        "M24": "none",
        "M25": "none",
        "M26": "none",
        "M27": "none",
        "M28": "none",
        "M29": "none",
        "M31": "none",
        "M32": "none",
        "M35": "none",
        "M36": "none",
    }
)
#: Our window is 28 days of tier H (ADR-024 §2.5); Compute Optimizer's default is 14.
OUR_WINDOW_DAYS = 28
#: Its five-minute maximum this far above our highest hourly mean is a sampling difference.
SAMPLING_MARGIN = 0.20
#: Traffic this far apart between its window and ours is a lookback difference.
LOOKBACK_MARGIN = 0.10


@dataclass(frozen=True)
class CoRecommendation:
    """What Compute Optimizer said about one resource (``cw_reader.co_recommendations``)."""

    arn: str
    kind: CoKind
    finding: str
    reasons: tuple[str, ...]
    direction: CoDirection
    lookback_days: int | None
    #: Its ``Cpu`` ``Maximum`` utilisation (%), the maximum of each five-minute interval.
    cpu_max: float | None
    #: It had a ``Memory`` utilisation metric.
    memory_seen: bool


@dataclass(frozen=True)
class CoFacts:
    """Our facts about the resource; None where we couldn't check."""

    #: Within Compute Optimizer's coverage rules (module docstring).
    covered: bool | None = None
    #: We read a memory metric for it.
    memory_read: bool | None = None
    #: Our highest hourly mean CPU over our window (%).
    hourly_cpu_max: float | None = None
    #: Mean demand of the last 14 days over the mean of our 28.
    window_change: float | None = None


class OptionEvalLike(Protocol):
    """An option row of a report (``map_option_eval``): another way to run the workload."""

    @property
    def option_id(self) -> str: ...
    @property
    def status(self) -> str: ...
    @property
    def saving(self) -> Range | None: ...


Ours = MoveEval | OptionEvalLike | None


def our_capacity(ours: Ours) -> Capacity | None:
    """The capacity direction of what we recommend (module docstring); None: no sizing claim
    (nothing recommended with a positive likely saving)."""
    if ours is None or ours.status != "recommended" or ours.saving is None:
        return None
    if ours.saving.p50 <= 0:
        return None
    move_id = getattr(ours, "move_id", None)
    if move_id is None:
        return "none"  # another option: another way to run it, not another size
    return MOVE_CAPACITY.get(move_id, "none")


def _agrees(mine: Capacity | None, theirs: CoDirection) -> bool:
    if mine in (None, "none"):
        return theirs == "keep"
    return mine == theirs


def _memory_one_sided(co: CoRecommendation, f: CoFacts) -> bool | None:
    """Memory seen on one side only; None when we don't know whether we read it."""
    sized_on_memory = any(r.startswith("Memory") for r in co.reasons)
    blind_down = co.direction == "down" and not co.memory_seen
    if not (sized_on_memory or blind_down):
        return False
    if f.memory_read is None:
        return None
    return (sized_on_memory and not f.memory_read) or (blind_down and f.memory_read)


#: The checks ``unchecked`` can name.
CO_CHECKS: tuple[str, ...] = ("memory", "sampling", "lookback")


def unchecked(co: CoRecommendation, facts: CoFacts) -> tuple[str, ...]:
    """The checks of ``compare_co`` that couldn't run for lack of facts: ``memory``,
    ``sampling`` and ``lookback``."""
    out: list[str] = []
    if _memory_one_sided(co, facts) is None:
        out.append("memory")
    if co.direction == "up" and (co.cpu_max is None or facts.hourly_cpu_max is None):
        out.append("sampling")
    if facts.window_change is None and (co.lookback_days or 14) < OUR_WINDOW_DAYS:
        out.append("lookback")
    return tuple(out)


def compare_co(
    ours: Ours,
    co: CoRecommendation | None,
    facts: CoFacts | None = None,
    *,
    also: Sequence[Ours] = (),
) -> CoReason | None:
    """None when we agree, else the reason (module docstring). ``ours`` is the recommended
    item with the largest likely saving, ``also`` the workload's other recommended items
    (#180 round 4 N3): when any item's capacity direction opposes its, that is the
    disagreement (memory, sampling and lookback still run first, then ``unexplained``);
    otherwise we agree when the top item does, or when another item sizes down or up as it
    does (follow-up E); else the top item is judged."""
    f = facts or CoFacts()
    if co is None or co.direction == "unavailable" or f.covered is False:
        return "co_excluded"
    mine = our_capacity(ours)
    opposed = any({our_capacity(o), co.direction} == {"down", "up"} for o in (ours, *also))
    if not opposed and _agrees(mine, co.direction):
        return None
    # Judges follow-up E: no item opposes it and another item sizes the way it does (the top
    # item is Spot, and we also cut the floor as it does): our sizing agrees with it.
    # (A capacity is up, down or none, so a keep never matches here.)
    if not opposed and any(our_capacity(o) == co.direction for o in also):
        return None
    move_id = getattr(ours, "move_id", None)
    if _memory_one_sided(co, f):
        return "memory_blind"
    if (
        co.direction == "up"
        and co.cpu_max is not None
        and f.hourly_cpu_max is not None
        and co.cpu_max >= f.hourly_cpu_max * (1 + SAMPLING_MARGIN)
    ):
        return "sampling"
    if (
        f.window_change is not None
        and abs(f.window_change - 1) >= LOOKBACK_MARGIN
        and (co.lookback_days or 14) < OUR_WINDOW_DAYS
    ):
        return "lookback"
    if opposed:
        return "unexplained"
    if mine is not None and mine != "none" and move_id in SCALING_MOVES:
        return "scaling_policy"
    if mine == "none":
        return "objective"
    if mine is None:
        return "no_claim"
    return "unexplained"
