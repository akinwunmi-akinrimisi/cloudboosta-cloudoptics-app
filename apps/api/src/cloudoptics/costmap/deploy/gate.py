"""The price check and the ±5% price-the-present gate (ADR-024 §4.3; plan Task 14; S43, S49).

**List cost against list cost (A1).** Both checks compare on the list basis: the bill's
``list_cost_usd`` (CUR 2.0 ``pricing_public_on_demand_cost``) against Price List rates, so
discounts, credits and commitments never enter either side.

1. **Price check** (``price_check``): tests our Price List mapping. For each bill line of the
   workload's nodes (``deploy_jobs.PRICE_CHECK_SQL``, the last 30 complete days), the SKU is the
   one whose ``usagetype`` is the line's usage type (a Region prefix such as ``USE1-`` aside) and
   that matches one of the present option's cost terms; Σ ``usage_quantity`` x rate must be within
   1% of Σ ``list_cost_usd``. A failure is a mapping bug: the workload stops ("couldn't check: our
   price mapping didn't match your bill"). Lines the option has no term for (data transfer,
   CloudWatch on an instance) are not the option's and are left out.

   - **Tiered SKUs** (PR 2 review I1). ``pricing_public_on_demand_cost`` is "the equivalent cost
     for the highest tier" ("If you have SKUs with multiple On-Demand public costs, the equivalent
     cost for the highest tier is displayed.",
     https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2-pricing.html, read
     22 Dec 2026), so a tiered line is priced at the highest tier, never a free tier. Whether
     "highest" means the highest price or the last ``beginRange`` is settled by owner action O5;
     until then a line whose two readings differ by more than 1% is not judged, never a mismatch.
   - **Missing list cost** (review I3). List cost is forward-only (A1b): a line with
     ``list_complete = False`` makes the check ``ok = None``, reason ``list_cost_missing``, and the
     workload ``not_judged`` ("your older bills don't include list prices yet"), never
     ``price_mismatch``.

2. **Simulator check** (``judge_workload``, ``gate``): the present simulated from its configured
   settings (``simulate.present_config``; never observed capacity, S43) and priced on the drivers
   the simulator models from demand, against the billed list cost of the same drivers' lines.
   ε = (simulated - billed) ÷ billed over the application's modeled workloads; judged only when the
   billed list cost ε compares (the gated drivers' lines) is at least 80% of the application's
   billed list cost (X18, decided 22 Dec 2026, #172 review I2: a Lambda-heavy application is
   honestly not judged); pass when |ε| ≤ 5%.

   - **Every gated driver needs bill lines** (#172 review I1). A gated driver the simulator gives
     a quantity for but no bill line was matched to (a Fargate service's GB-hours missing from
     the lines) would count on the simulated side only: the workload is ``not_judged``
     (``unmapped_driver``), never a false fail.
   - **Lines of a gated driver's family that no term names.** A bill line of one of the
     option's own services (by the line's ``service_code``) that matches no term, and whose usage
     type is of the family of one of the drivers the simulator models from demand
     (``DRIVER_FAMILIES``), is billed usage the present does not model: Spot hours of a
     mixed-instances group, priced by the simulator as On-Demand. When their list cost passes 1%
     of the gated drivers' list cost the workload is ``not_judged`` (``unmatched_lines``); at
     exactly 1% it is judged. The families are an allow-list (#172 review round 2 I-1, decided
     22 Dec 2026): anything else billed under the service (EBS volumes of any type, IOPS and
     throughput, data transfer, NAT, public IPv4) never counts.
   - Quantities the simulator does not model from demand (EBS, storage: ``fixed_monthly``) are
     not gated: they would only copy the bill.
   - **Lambda presents** are gated on requests and provisioned concurrency only (§4.2): their
     GB-seconds come from memory derived from the billed GB-seconds, so comparing them with the
     bill is circular. The present front door (an ALB's consumed LCUs) is not simulated yet, so it
     is not gated either.

Pure (S40).
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

from cloudoptics.costmap.deploy.simulate import (
    Sample,
    list_rate,
    needs_calibration,
    price,
    quantise,
    simulate,
)
from cloudoptics.costmap.deploy.types import CouldntCheck, OptionConfig
from cloudoptics.costmap.options.rates import (
    SPOT_SERVICE,
    CouldntPrice,
    RateCard,
    RateRow,
    matches,
)
from cloudoptics.costmap.options.rates import (
    bare_usage_type as bare_usage_type,  # one definition, shared with the rate card
)
from cloudoptics.costmap.options.schema import PLACEHOLDERS, PriceRef
from cloudoptics.costmap.report.copy import REASON_TEXT

if TYPE_CHECKING:
    from cloudoptics.costmap.options.schema import Option
    from cloudoptics.costmap.profile.calibrate import Calibration

MAPPING_TOLERANCE = Decimal("0.01")
EPS_MAX = Decimal("0.05")
COVERAGE_MIN = Decimal("0.80")
#: Unmatched lines of the option's services above this share of the gated list cost stop the
#: workload (#172 review I1); the same 1% as the price check.
UNMATCHED_MAX = Decimal("0.01")
#: The usage-type families of each driver the simulator models from demand, on the bare usage
#: type (#172 review round 2 I-1): only an unmatched line of one of these counts. EC2 instance
#: hours bill as BoxUsage (On-Demand), SpotUsage, DedicatedUsage, HostUsage and CPUCredits
#: (burstable surplus); Fargate as Fargate-* and SpotUsage-Fargate-*; Lambda as Request and
#: GB-Second (with Provisioned-* for provisioned concurrency).
_EC2_HOURS = re.compile(r"^(boxusage|spotusage|dedicatedusage|hostusage|cpucredits)(:|$)")
_FARGATE = re.compile(r"^(fargate-|spotusage-fargate)")
DRIVER_FAMILIES: Mapping[str, re.Pattern[str]] = {
    "instance_hours": _EC2_HOURS,
    "vcpu_seconds": _FARGATE,
    "mem_gb_seconds": _FARGATE,
    "requests": re.compile(r"^request"),
    "gb_seconds": re.compile(r"gb-second"),
    "provisioned_gb_seconds": re.compile(r"provisioned"),
    "provisioned_duration_gb_seconds": re.compile(r"provisioned"),
}

#: Drivers a present is gated on, where not every simulated driver is (§4.2).
GATED_DRIVERS: Mapping[str, frozenset[str]] = {
    "lambda_event": frozenset(
        {"requests", "provisioned_gb_seconds", "provisioned_duration_gb_seconds"}
    ),
}
#: A CUR usage type's Region prefix ("USE1-", "EUW2-", "APS3-"); the Price List's ``usagetype``
#: for us-east-1 has none.

GateStatus = Literal["pass", "fail", "not_judged"]
WorkloadStatus = Literal["modeled", "couldnt_check", "price_mismatch", "not_judged"]


@dataclass(frozen=True)
class PricedLine:
    """One workload node's bill line over the window (``PRICE_CHECK_SQL``)."""

    node_id: str
    usage_type: str
    usage_quantity: Decimal
    list_cost_usd: Decimal | None
    #: Every summed row had a list cost (else ``list_cost_usd`` is not a whole sum).
    list_complete: bool
    #: The CUR product code of the line (``cost_resource_daily.service_code``); "" if unknown.
    service_code: str = ""
    #: Σ ``effective_cost_usd`` (amortised, after discounts) of the summed rows.
    effective_cost_usd: Decimal | None = None
    #: Σ ``sp_effective_usd`` + ``ri_effective_usd`` (X9): what a Savings Plan or reservation
    #: covered; ``None`` when a summed row predates X9 (not a whole sum).
    covered_usd: Decimal | None = None


@dataclass(frozen=True)
class PriceCheck:
    """``ok``: within 1%; ``None``: not judged (``reason`` says why)."""

    ok: bool | None
    diff_share: Decimal | None
    lines: int
    reason: str | None
    #: Billed list cost of the checked lines, by the option's driver (the simulator check reads it).
    billed_by_driver: Mapping[str, Decimal] = field(default_factory=dict)
    #: (bare usage type, list cost) of lines of the option's own services no term names (I1).
    unmatched: tuple[tuple[str, Decimal], ...] = ()


@dataclass(frozen=True)
class WorkloadGate:
    """One workload's part of the gate. Money is unrounded (ε rounds once, #172 review M2)."""

    workload_id: str
    simulated_list_usd: Decimal | None
    billed_list_usd: Decimal | None
    status: WorkloadStatus
    reason_key: str | None
    detail: str | None = None


@dataclass(frozen=True)
class GateResult:
    status: GateStatus
    eps: Decimal | None
    coverage: Decimal
    reason_key: str | None


def _term_filters(
    ref: PriceRef, variant: str | None, context: Mapping[str, str]
) -> dict[str, str] | CouldntPrice:
    """A term's filters for one bill line: placeholders filled where known, left out where not
    (the line's own usage type names what they would pin, such as the instance type); the
    variant's ``by_variant`` filters added. A ref with ``by_variant`` and no known variant names
    no product: couldn't price, as the rate card's ``concrete`` (#181 review M1)."""
    values = dict(context)
    if variant:
        values["$variant"] = variant
    out: dict[str, str] = {}
    for key, value in ref.filters.items():
        if value in PLACEHOLDERS:
            if values.get(value):
                out[key] = values[value]
        else:
            out[key] = value
    if ref.by_variant:
        if variant is None or variant not in ref.by_variant:
            return CouldntPrice("no_sku", f"{ref.service}: a variant is needed to pick a price")
        out.update(ref.by_variant[variant])
    return out


def _line_skus(
    line: PricedLine,
    option: Option,
    region: str,
    rates: RateCard,
    variant: str | None,
    context: Mapping[str, str],
    skipped: list[CouldntPrice] | None = None,
) -> dict[str, tuple[str, list[RateRow]]] | CouldntPrice:
    """The SKUs (with their term's driver and rows) of the option whose usage type is the
    line's and whose filters match, or why the option's rows couldn't be read. A term whose
    service has no rows in the region (missing, or its refresh failed) is passed over and its
    reason added to ``skipped``: the line may still be another term's."""
    wanted = bare_usage_type(line.usage_type)
    found: dict[str, tuple[str, list[RateRow]]] = {}
    for term in option.cost:
        ref = term.price_ref
        if ref is None or ref.service == SPOT_SERVICE:
            continue
        rows = rates.service_rows(ref.service, region)
        if isinstance(rows, CouldntPrice):
            if rows.reason in ("region_missing", "refresh_failed"):
                if skipped is not None:
                    skipped.append(rows)
                continue  # this term's service has no rows to hold the line
            return rows
        filters = _term_filters(ref, variant, context)
        if isinstance(filters, CouldntPrice):
            return filters
        for row in rows:
            if bare_usage_type(row.attrs.get("usagetype", "")) != wanted:
                continue
            if matches(row.attrs, filters):
                hit = found.setdefault(row.sku, (term.driver, []))
                if row not in hit[1]:
                    hit[1].append(row)
    return found


def _line_rate(
    line: PricedLine,
    option: Option,
    region: str,
    rates: RateCard,
    variant: str | None,
    context: Mapping[str, str],
) -> tuple[str, Decimal] | CouldntPrice | None:
    """(driver, list rate) of the one SKU the line is billed under, ``None`` when no term of the
    option names the line, or why it couldn't be priced."""
    found = _line_skus(line, option, region, rates, variant, context)
    if isinstance(found, CouldntPrice):
        return found
    if not found:
        return None
    if len(found) > 1:
        return CouldntPrice("many_skus", f"{len(found)} SKUs match {line.usage_type}")
    driver, rows = next(iter(found.values()))
    rate = list_rate(rows, strict=True)
    if isinstance(rate, CouldntPrice):
        return rate
    return driver, rate


@dataclass(frozen=True)
class Billed:
    """The bill lines an option's terms name, by driver (plan Task 25, the ``bill.qty:<driver>``
    facts): Σ usage quantity and Σ list cost (``None`` when a summed line has none, X9), and the
    option variants the lines tell apart: those a line matched when other variants didn't
    (Aurora's instance and storage lines name its storage configuration; its I/O line, which
    every variant prices alike, names none). ``usage_types``: per driver, the usage types
    (without their Region prefix) of the lines it counts; ``unnamed``: the lines no term names,
    by usage type, with their list cost (``None`` when one has none), left out of the
    quantities (review #262 B1: an Aurora cluster's second instance class or its Serverless
    capacity)."""

    quantity: Mapping[str, Decimal]
    list_usd: Mapping[str, Decimal | None]
    variants: frozenset[str]
    usage_types: Mapping[str, frozenset[str]] = field(default_factory=dict)
    unnamed: Mapping[str, Decimal | None] = field(default_factory=dict)


def billed_quantities(
    lines: Sequence[PricedLine],
    option: Option,
    region: str,
    rates: RateCard,
    *,
    context: Mapping[str, str] | None = None,
) -> Billed | CouldntPrice:
    """Each bill line's driver under ``option``: the one SKU, in any of the option's variants,
    whose usage type is the line's (``_line_skus``; no rate is read, so a tiered SKU counts).
    A line no term names is not the option's and is left out. Fail closed: a line that matches
    more than one SKU, or different drivers under different variants, gives ``many_skus``, and
    rows that couldn't be read give their reason, so no quantity is ever a partial sum; a line
    no term names while some term's rows were missing gives that reason too, as the line may
    be that term's (an EKS bill with no EKS prices is not "no extended support", #184 I3)."""
    quantity: dict[str, Decimal] = defaultdict(Decimal)
    listed: dict[str, Decimal | None] = {}
    variants: set[str] = set()
    types: dict[str, set[str]] = defaultdict(set)
    unnamed: dict[str, Decimal | None] = {}
    for line in sorted(lines, key=lambda x: (x.node_id, x.usage_type, x.service_code)):
        drivers: set[str] = set()
        tried: list[str | None] = list(option.variants) or [None]
        skipped: list[CouldntPrice] = []
        named: list[str] = []
        for variant in tried:
            found = _line_skus(line, option, region, rates, variant, context or {}, skipped)
            if isinstance(found, CouldntPrice):
                return found
            if len(found) > 1:
                return CouldntPrice("many_skus", f"{len(found)} SKUs match {line.usage_type}")
            if found:
                drivers.add(next(iter(found.values()))[0])
                if variant is not None:
                    named.append(variant)
        if len(named) < len(tried):
            variants.update(named)
        cost = line.list_cost_usd if line.list_complete else None
        usage = bare_usage_type(line.usage_type)
        if not drivers:
            if skipped:
                return skipped[0]
            before = unnamed.get(usage, Decimal(0))
            unnamed[usage] = None if before is None or cost is None else before + cost
            continue
        if len(drivers) > 1:
            return CouldntPrice("many_skus", f"{line.usage_type} names {len(drivers)} drivers")
        driver = drivers.pop()
        quantity[driver] += line.usage_quantity
        types[driver].add(usage)
        before = listed.get(driver, Decimal(0))
        listed[driver] = None if before is None or cost is None else before + cost
    return Billed(
        dict(quantity),
        listed,
        frozenset(variants),
        {driver: frozenset(found) for driver, found in types.items()},
        unnamed,
    )


def price_check(
    lines: Sequence[PricedLine],
    option: Option,
    region: str,
    rates: RateCard,
    *,
    variant: str | None = None,
    context: Mapping[str, str] | None = None,
) -> PriceCheck:
    """Σ quantity x Price List rate against Σ list cost of the same lines, within 1%."""
    if any(not line.list_complete or line.list_cost_usd is None for line in lines):
        return PriceCheck(None, None, len(lines), "list_cost_missing")
    expected = Decimal(0)
    billed = Decimal(0)
    by_driver: dict[str, Decimal] = defaultdict(Decimal)
    unmatched: list[tuple[str, Decimal]] = []
    services = option_services(option)
    checked = 0
    for line in sorted(lines, key=lambda x: (x.node_id, x.usage_type)):
        got = _line_rate(line, option, region, rates, variant, context or {})
        if got is None:
            if line.service_code in services:
                assert line.list_cost_usd is not None  # checked above
                unmatched.append((bare_usage_type(line.usage_type), line.list_cost_usd))
            continue
        if isinstance(got, CouldntPrice):
            return PriceCheck(None, None, len(lines), got.reason)
        driver, rate = got
        assert line.list_cost_usd is not None  # checked above
        expected += line.usage_quantity * rate
        billed += line.list_cost_usd
        by_driver[driver] += line.list_cost_usd
        checked += 1
    if not checked:
        return PriceCheck(None, None, 0, "no_priced_lines")
    if billed == 0:
        ok = expected == 0
        return PriceCheck(
            ok,
            None if ok else Decimal(1),
            checked,
            None if ok else "price_mapping",
            dict(by_driver),
            tuple(unmatched),
        )
    diff = (expected - billed) / billed
    ok = abs(diff) <= MAPPING_TOLERANCE
    return PriceCheck(
        ok,
        quantise(diff),
        checked,
        None if ok else "price_mapping",
        dict(by_driver),
        tuple(unmatched),
    )


def option_services(option: Option) -> frozenset[str]:
    """The Price List services of the option's On-Demand terms (CUR's product codes)."""
    return frozenset(
        t.price_ref.service
        for t in option.cost
        if t.price_ref is not None and t.price_ref.service != SPOT_SERVICE
    )


def unmatched_cost(check: PriceCheck, drivers: Sequence[str]) -> Decimal:
    """List cost of the unmatched lines of the drivers' usage families (``DRIVER_FAMILIES``)."""
    families = [DRIVER_FAMILIES[d] for d in drivers if d in DRIVER_FAMILIES]
    return sum(
        (cost for usage, cost in check.unmatched if any(f.search(usage) for f in families)),
        Decimal(0),
    )


def demand_drivers(cfg: OptionConfig, q: Mapping[str, float]) -> list[str]:
    """The simulated drivers that follow demand (not ``fixed_monthly``)."""
    fixed = {driver for driver, _ in cfg.fixed_monthly}
    return [d for d in sorted(q) if d not in fixed]


def gated_drivers(cfg: OptionConfig, q: Mapping[str, float]) -> list[str]:
    """The simulated drivers the gate compares: those that follow demand (not ``fixed_monthly``),
    and for a Lambda present only requests and provisioned concurrency."""
    allowed = GATED_DRIVERS.get(cfg.option_id)
    return [d for d in demand_drivers(cfg, q) if allowed is None or d in allowed]


def judge_workload(
    workload_id: str,
    present: OptionConfig | CouldntCheck,
    lines: Sequence[PricedLine],
    option: Option | None,
    calib: Calibration | None,
    demand_h: Sequence[float | None],
    region: str,
    rates: RateCard,
    *,
    start_how: int = 0,
) -> WorkloadGate:
    """One workload's part of the gate: its price check, then its simulated present against the
    bill. Nothing here raises for a workload we can't model: it is listed with its reason."""

    def out(status: WorkloadStatus, reason: str | None, detail: str | None = None) -> WorkloadGate:
        return WorkloadGate(workload_id, None, None, status, reason, detail)

    if isinstance(present, CouldntCheck):
        return out("couldnt_check", present.reason_key, present.detail)
    if option is None:
        return out("couldnt_check", "not_modelled", "this kind of workload isn't modelled yet")
    check = price_check(
        lines, option, region, rates, variant=present.variant, context=present.context
    )
    if check.ok is None:
        return out("not_judged", check.reason)
    if not check.ok:
        return out("price_mismatch", "price_mapping", "our price mapping didn't match your bill")
    if needs_calibration(present) and calib is None:
        return out("couldnt_check", "calibration", "not enough history to fit CPU per request")
    sample = Sample(
        b=calib.b if calib is not None else 0.0,
        mem_gb=present.mem_gb if present.mem_gb is not None else 1.0,
        cache_hit=0.0,
        lmi_conc_per_vcpu=1.0,
        eps=0.0,
        k=1.0,
    )
    try:
        q = simulate(present, demand_h, calib, sample, start_how=start_how)
    except ValueError as exc:
        return out("couldnt_check", "not_modelled", str(exc))
    gated = gated_drivers(present, q)
    billed = sum((check.billed_by_driver.get(d, Decimal(0)) for d in gated), Decimal(0))
    if not any(d in check.billed_by_driver for d in gated):
        return out("not_judged", "no_bill_lines")
    unmapped = [d for d in gated if q[d] > 0 and d not in check.billed_by_driver]
    if unmapped:
        return out("not_judged", "unmapped_driver", ", ".join(unmapped))
    # The families of every driver that follows demand: a Lambda's GB-seconds are not gated
    # (circular, §4.2) but an unmatched GB-second line is still Lambda usage the present misses.
    if unmatched_cost(check, demand_drivers(present, q)) > UNMATCHED_MAX * billed:
        return out("not_judged", "unmatched_lines", REASON_TEXT["unmatched_lines"])
    simulated = price(
        {d: q[d] for d in gated},
        option,
        present.variant,
        region,
        rates,
        context=present.context,
        platform=present.platform,
    )
    if isinstance(simulated, CouldntPrice):
        return out("couldnt_check", "couldnt_price", simulated.detail)
    # Unrounded (#172 review M2, S44): ε sums these and rounds once; the report rounds each
    # stored amount once when it writes the gate.
    return WorkloadGate(workload_id, simulated, billed, "modeled", None)


def gate(app_billed_list_usd: Decimal | None, workloads: Sequence[WorkloadGate]) -> GateResult:
    """The application's gate: ε over the modeled workloads, judged at ≥ 80% coverage, passed at
    |ε| ≤ 5%. Every failure to judge is ``not_judged`` with a reason, never a pass."""
    modeled = [w for w in workloads if w.status == "modeled"]
    if app_billed_list_usd is None:
        return GateResult("not_judged", None, Decimal(0), "list_cost_missing")
    # X18 (#172 review I2): the billed list cost ε compares (the gated drivers' lines), not the
    # modeled workloads' whole cost: an application mostly billed on drivers the gate leaves
    # out (a Lambda's GB-seconds) is not judged, never passed by construction.
    covered = sum((w.billed_list_usd or Decimal(0) for w in modeled), Decimal(0))
    coverage = quantise(covered / app_billed_list_usd) if app_billed_list_usd > 0 else Decimal(0)
    if not modeled:
        return GateResult("not_judged", None, coverage, "nothing_modelled")
    if coverage > 1:
        # #172 review M1: the gated lines can't cost more than the whole application; the two
        # sides were read differently. Not judged, and never capped to 100%.
        return GateResult("not_judged", None, coverage, "coverage_inconsistent")
    if coverage < COVERAGE_MIN:
        return GateResult("not_judged", None, coverage, "coverage")
    simulated = sum((w.simulated_list_usd or Decimal(0) for w in modeled), Decimal(0))
    billed = sum((w.billed_list_usd or Decimal(0) for w in modeled), Decimal(0))
    if billed <= 0:
        return GateResult("not_judged", None, coverage, "no_bill_lines")
    eps = (simulated - billed) / billed
    status: GateStatus = "pass" if abs(eps) <= EPS_MAX else "fail"
    return GateResult(status, quantise(eps), coverage, None if status == "pass" else "eps")
