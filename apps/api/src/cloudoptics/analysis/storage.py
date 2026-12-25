"""Billing-only storage rules (PRD v2 4c, ADR-031): S3 storage classes and RDS io1/io2.

They read the per-resource CUR lines in ``cost_resource_daily`` (``analysis/billing.py``
loads them) and nothing else, so they work before any inventory scan:

- R14 ``R14_s3_ia_reads``: a bucket in S3 Standard-IA, One Zone-IA or Glacier Instant
  Retrieval whose retrieval and early-delete fees make it cost more than S3 Standard would.
- R14 ``R14_s3_int_frequent``: a bucket in S3 Intelligent-Tiering where nothing left the
  Frequent Access tier for 30 days, so the monitoring fee bought nothing.
- R3b ``R3b_rds_piops_gp3``: an RDS DB instance on io1 or io2 whose provisioned IOPS fit
  inside what gp3 includes at no charge.

Savings are at the tenant's own rate (``effective_rate``) over the 30 days up to the newest
bill day, and each rule fails closed: when the bill cannot support the conclusion, nothing
is recommended. Formulas, assumptions and sources: docs/adr/031-more-savings-rules-from-
the-bill.md.
"""

from __future__ import annotations

import calendar
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from cloudoptics.analysis.billing import (
    HIGH_CONFIDENCE_DAYS,
    STILL_BILLED_DAYS,
    WINDOW_DAYS,
    _Billed,
    _billed_resource,
    _confidence,
    _evidence,
    _window,
    bare_usage_type,
    short_id,
)
from cloudoptics.analysis.registry import RuleSpec
from cloudoptics.analysis.rules import (
    BilledUsage,
    Candidate,
    Context,
    Resource,
    _cli,
    _region_args,
    env_factor,
)

# A recommendation must save at least this much a month (USD, the tenant's own rates).
MIN_SAVING_USD = 1.0

# --- R14: S3 storage classes --------------------------------------------------------------

S3 = "AmazonS3"
# Infrequent-access classes with instant reads (S3 usage-type table, read 25 Dec 2026).
_IA_CLASSES = {
    "SIA": "S3 Standard-IA",
    "ZIA": "S3 One Zone-IA",
    "GIR": "S3 Glacier Instant Retrieval",
}
_IA_STORAGE = {f"TimedStorage-{c}-{s}": c for c in _IA_CLASSES for s in ("ByteHrs", "SmObjects")}
_IA_RETRIEVAL = {f"Retrieval-{c}" for c in _IA_CLASSES}
_IA_EARLY_DELETE = {f"EarlyDelete-{c}{s}" for c in _IA_CLASSES for s in ("", "-SmObjects")}
_STANDARD = "TimedStorage-ByteHrs"
_INT_FREQUENT = "TimedStorage-INT-FA-ByteHrs"
_INT_LOWER = {f"TimedStorage-INT-{t}-ByteHrs" for t in ("IA", "AIA", "AA", "DAA")}
_INT_MONITORING = "Monitoring-Automation-INT"
# R14_s3_int_frequent: data billed on the newest day may be at most this many times the data
# billed 30 days before. More means much of it is new and may still move to a cheaper tier.
INT_GROWTH_LIMIT = 2.0


@dataclass
class _Bucket:
    lines: list[tuple[str, BilledUsage]] = field(default_factory=list)

    def of(self, *kinds: str | set[str]) -> list[BilledUsage]:
        wanted = {k for kind in kinds for k in ([kind] if isinstance(kind, str) else kind)}
        return [line for kind, line in self.lines if kind in wanted]


def _billed(lines: list[BilledUsage], key: tuple[str, str, str]) -> _Billed:
    b = _Billed(*key)
    for line in lines:
        b.add(line)
    return b


def _s3(ctx: Context) -> tuple[date, dict[tuple[str, str, str], _Bucket]] | None:
    found = _window(ctx)
    if found is None:
        return None
    end, lines = found
    buckets: dict[tuple[str, str, str], _Bucket] = defaultdict(_Bucket)
    for line in lines:
        if line.service_code == S3:
            key = (line.account_id, line.region_id, line.resource_id)
            buckets[key].lines.append((bare_usage_type(line.usage_type), line))
    return end, buckets


def _standard_rates(buckets: dict[tuple[str, str, str], _Bucket]) -> dict[tuple[str, str], float]:
    """Each account and Region's own S3 Standard rate: cost / GB-months over every bucket.

    S3 Standard is priced in falling tiers (first 50 TB, next 450 TB, over 500 TB), so the
    average rate is never below the rate of the next GB: pricing the moved data at the
    average over-states its cost, which under-states the saving.
    """
    sums: dict[tuple[str, str], list[float]] = defaultdict(lambda: [0.0, 0.0])
    for (account, region, _), bucket in buckets.items():
        for line in bucket.of(_STANDARD):
            if line.cost > 0 and line.quantity > 0:
                sums[(account, region)][0] += line.cost
                sums[(account, region)][1] += line.quantity
    return {key: cost / qty for key, (cost, qty) in sums.items()}


def _still_billed(b: _Billed, end: date) -> bool:
    return bool(b.days) and max(b.days) >= end - timedelta(STILL_BILLED_DAYS)


def _s3_fix(name: str, from_class: str) -> dict[str, Any]:
    saved = f"{name}-lifecycle.json"
    return {
        "steps": [
            _cli("aws", "s3api", "get-bucket-lifecycle-configuration", "--bucket", name)
            + f" > {saved}",
            _cli("aws", "s3api", "put-bucket-lifecycle-configuration", "--bucket", name,
                 "--lifecycle-configuration", f"file://{name}-lifecycle-new.json"),
            _cli("aws", "s3", "cp", f"s3://{name}/", f"s3://{name}/", "--recursive",
                 "--storage-class", "STANDARD"),
        ],
        "rollback": [
            _cli("aws", "s3api", "put-bucket-lifecycle-configuration", "--bucket", name,
                 "--lifecycle-configuration", f"file://{saved}"),
        ],
        "notes": f"The first command saves the bucket's lifecycle rules to {saved}. Copy it "
        f"to {name}-lifecycle-new.json without the transition to {from_class}, then put it "
        "back with the second command. If your application uploads straight into "
        f"{from_class}, change its upload setting to S3 Standard too. The last command moves "
        "the objects already there back to S3 Standard; in a versioned bucket it leaves the "
        "old copies as noncurrent versions, which are billed until a lifecycle rule expires "
        "them. If the bucket has a no-lifecycle-configuration error at the first step, the "
        "objects were uploaded straight into that class: skip to the upload setting.",
    }  # fmt: skip


def s3_infrequent_reads(ctx: Context, resources: list[Resource]) -> Iterator[Candidate]:
    """R14_s3_ia_reads.

    now   = storage in the class (``TimedStorage-<class>-ByteHrs`` and ``-SmObjects``)
            + retrieval (``Retrieval-<class>``) + early-delete fees (``EarlyDelete-<class>``)
    after = the same GB-months x the account and Region's own S3 Standard rate
    Standard has no retrieval fee, no minimum storage duration and no small-object minimum.
    Conservative: the small-object GB-months (objects under 128 KB billed as 128 KB) are
    priced in Standard although Standard bills their real size; the higher request prices
    of the class are not counted; the Standard rate is the average, not the marginal tier.
    A bucket billed on fewer days than the window is not scaled up to a month.
    One-off cost not in the monthly figure: copying existing objects back reads each one
    once (one retrieval fee).
    """
    found = _s3(ctx)
    if found is None:
        return
    end, buckets = found
    rates = _standard_rates(buckets)
    for key, bucket in sorted(buckets.items()):
        stored = bucket.of(set(_IA_STORAGE))
        if not stored:
            continue
        rate = rates.get(key[:2])
        if rate is None:
            continue  # no S3 Standard in this account and Region: the move cannot be priced
        retrieval = sum(line.cost for line in bucket.of(_IA_RETRIEVAL))
        early = sum(line.cost for line in bucket.of(_IA_EARLY_DELETE))
        b = _billed(stored + bucket.of(_IA_RETRIEVAL, _IA_EARLY_DELETE), key)
        storage_cost = sum(line.cost for line in stored)
        gb_months = sum(line.quantity for line in stored)
        cost_now = storage_cost + retrieval + early
        cost_after = gb_months * rate
        if cost_now - cost_after < MIN_SAVING_USD or not _still_billed(_billed(stored, key), end):
            continue
        r = _billed_resource(ctx, b, "s3_bucket", key[2], None)
        if ctx.settings.ignores(r.tags):
            continue
        classes = sorted({_IA_STORAGE[k] for k, _ in bucket.lines if k in _IA_STORAGE})
        names = ", ".join(_IA_CLASSES[c] for c in classes)
        notes = ["copy_reads_each_object_once"]
        confidence = _confidence(len(b.days), notes)
        yield Candidate(
            rule_id="R14_s3_ia_reads",
            rule_version=1,
            type="s3_storage_class_to_standard",
            resource=r,
            title=f"Move bucket {key[2]} back to S3 Standard: reading it in {names} costs more "
            "than the storage saves",
            current_config={"storageClass": names, "storedGbMonth": round(gb_months, 1),
                            "retrievalUsd": round(retrieval, 2), "earlyDeleteUsd": round(early, 2)},
            recommended_config={"storageClass": "STANDARD"},
            cost_now=cost_now,
            cost_after=cost_after,
            basis="effective_rate",
            effort="S",
            reversibility="reversible",
            confidence=confidence,
            confidence_notes=notes,
            risk_factors=env_factor(r.tags),
            evidence=[
                {"kind": "storageClass", "value": names},
                {"kind": "storedGbMonth", "value": round(gb_months, 1), "days": WINDOW_DAYS},
                {"kind": "retrievalUsd", "value": round(retrieval, 2), "days": WINDOW_DAYS},
                {"kind": "earlyDeleteUsd", "value": round(early, 2), "days": WINDOW_DAYS},
                {"kind": "standardUsdGbMonth", "value": round(rate, 5)},
                *_evidence(b, end),
            ],
            rule_config={"windowDays": WINDOW_DAYS, "minSavingUsd": MIN_SAVING_USD},
            console_steps=[
                "Open the bucket in the S3 console and choose the Management tab.",
                f"Under Lifecycle rules, edit the rule that moves objects to {names} and remove "
                "that transition (or limit it to data that is rarely read).",
                f"If your application uploads straight into {names}, change it to upload "
                "into S3 Standard.",
                "To bring back the objects already there, select them on the Objects tab, "
                "choose Actions, then Edit storage class, and choose Standard. Each object is "
                "read once to do this, which costs one retrieval fee.",
            ],
            fix=_s3_fix(key[2], names),
        )  # fmt: skip


def _gb(line: BilledUsage) -> float:
    """A day's GB-month quantity as GB: the day's share is 1 / days in its month."""
    return line.quantity * calendar.monthrange(line.day.year, line.day.month)[1]


def s3_intelligent_tiering_frequent(ctx: Context, resources: list[Resource]) -> Iterator[Candidate]:
    """R14_s3_int_frequent.

    Intelligent-Tiering Frequent Access storage and requests cost the same as S3 Standard in
    every Region (Price List, 25 Dec 2026), so for data that never leaves Frequent Access
    the monitoring fee (``Monitoring-Automation-INT``, per object a month) is the whole
    difference: saving = that fee over the last 30 days.
    Conditions (fail closed): Frequent Access billed from the first day of the window to
    within STILL_BILLED_DAYS of its end on at least HIGH_CONFIDENCE_DAYS days (data older
    than 30 days that is not read moves to Infrequent Access, so none moving means the old
    data is read); no bytes in any lower tier; the newest day's data at most
    INT_GROWTH_LIMIT times the first day's (new data may still cool).
    One-off cost not in the monthly figure: copying objects back to Standard is one COPY
    request per object (Requests-Tier1, about two months of the fee).
    """
    found = _s3(ctx)
    if found is None:
        return
    end, buckets = found
    start = end - timedelta(days=WINDOW_DAYS - 1)
    for key, bucket in sorted(buckets.items()):
        frequent = [line for line in bucket.of(_INT_FREQUENT) if line.quantity > 0]
        fees = bucket.of(_INT_MONITORING)
        if not frequent or not fees:
            continue
        lower = sum(line.quantity for line in bucket.of(_INT_LOWER))
        if lower > 0:
            continue  # data is moving to cheaper tiers: the fee is buying something
        by_day: dict[date, float] = defaultdict(float)
        for line in frequent:
            by_day[line.day] += _gb(line)
        days = sorted(by_day)
        if len(days) < HIGH_CONFIDENCE_DAYS or days[0] > start:
            continue  # newer than the window: its data has not had 30 days to cool
        if days[-1] < end - timedelta(STILL_BILLED_DAYS):
            continue
        if by_day[days[-1]] > INT_GROWTH_LIMIT * by_day[days[0]]:
            continue
        fee = sum(line.cost for line in fees)
        if fee < MIN_SAVING_USD:
            continue
        b = _billed(frequent + fees, key)
        r = _billed_resource(ctx, b, "s3_bucket", key[2], None)
        if ctx.settings.ignores(r.tags):
            continue
        storage_cost = sum(line.cost for line in frequent)
        name = key[2]
        yield Candidate(
            rule_id="R14_s3_int_frequent",
            rule_version=1,
            type="s3_intelligent_tiering_to_standard",
            resource=r,
            title=f"Move bucket {name} from S3 Intelligent-Tiering to S3 Standard: none of its "
            f"data moved to a cheaper tier in {WINDOW_DAYS} days",
            current_config={"storageClass": "INTELLIGENT_TIERING",
                            "monitoringUsd": round(fee, 2)},
            recommended_config={"storageClass": "STANDARD"},
            cost_now=storage_cost + fee,
            cost_after=storage_cost,
            basis="effective_rate",
            effort="S",
            reversibility="reversible",
            confidence="medium",
            confidence_notes=["access_pattern_may_change", "copy_costs_two_months_of_fees"],
            risk_factors=[*env_factor(r.tags), {"factor": "loses_automatic_tiering", "points": 10}],
            evidence=[
                {"kind": "monitoringUsd", "value": round(fee, 2), "days": WINDOW_DAYS},
                {"kind": "lowerTierGbMonth", "value": 0, "days": WINDOW_DAYS},
                {"kind": "storedGbMonth", "value": round(sum(f.quantity for f in frequent), 1),
                 "days": WINDOW_DAYS},
                *_evidence(b, end),
            ],
            rule_config={"windowDays": WINDOW_DAYS, "minSavingUsd": MIN_SAVING_USD,
                         "growthLimit": INT_GROWTH_LIMIT},
            console_steps=[
                "Open the bucket in the S3 console and choose the Management tab.",
                "Under Lifecycle rules, remove the transition to Intelligent-Tiering, and "
                "change any upload that asks for Intelligent-Tiering to S3 Standard.",
                "To move the objects already there, select them on the Objects tab, choose "
                "Actions, then Edit storage class, and choose Standard.",
            ],
            fix=_s3_fix(name, "S3 Intelligent-Tiering"),
        )  # fmt: skip


def s3_storage_classes(ctx: Context, resources: list[Resource]) -> Iterator[Candidate]:
    """R14: both S3 storage-class rules (they read disjoint usage types)."""
    yield from s3_infrequent_reads(ctx, resources)
    yield from s3_intelligent_tiering_frequent(ctx, resources)


# --- R3b: RDS io1/io2 to gp3 ---------------------------------------------------------------

# gp3 on RDS includes this many IOPS (and 125 MiB/s) at every size and engine; from 400 GiB
# (200 GiB for Oracle) 12,000 IOPS and 500 MiB/s, except SQL Server (Amazon RDS DB instance
# storage, read 25 Dec 2026).
GP3_BASELINE_IOPS = 3000
GP3_BASELINE_MIBPS = 125
GP3_LARGE_IOPS = 12000
GP3_LARGE_MIBPS = 500
_LARGE_FROM_GIB = {
    "postgres": 400, "mysql": 400, "mariadb": 400, "db2-se": 400, "db2-ae": 400,
    "oracle-ee": 200, "oracle-se2": 200, "oracle-ee-cdb": 200, "oracle-se2-cdb": 200,
}  # fmt: skip
# gp3 can cost a little more per GB than io1/io2 for the same engine and deployment: at
# most 2.3% (Oracle io2 in ap-northeast-2) in the Price List of 25 Dec 2026, every Region
# and engine (tests/fixtures/pricing/rules_4c_prices.json). The after-cost allows 3%.
GP3_GB_MARGIN = 0.03

# Usage type -> (volume type, Multi-AZ); RDS Price List, read 25 Dec 2026.
_RDS_IOPS = {
    "RDS:PIOPS": ("io1", False),
    "RDS:Multi-AZ-PIOPS": ("io1", True),
    "RDS:IO2-PIOPS": ("io2", False),
    "RDS:Multi-AZ-IO2-PIOPS": ("io2", True),
}
_RDS_STORAGE = {
    "RDS:PIOPS-Storage": ("io1", False),
    "RDS:Multi-AZ-PIOPS-Storage": ("io1", True),
    "RDS:PIOPS-Storage-IO2": ("io2", False),
    "RDS:Multi-AZ-PIOPS-Storage-IO2": ("io2", True),
}


def _per_day(lines: list[BilledUsage]) -> dict[date, float]:
    """Provisioned GB or IOPS each day: the daily GB-month or IOPS-month quantity x days in
    the month (RDS prorates both by the hour)."""
    out: dict[date, float] = defaultdict(float)
    for line in lines:
        out[line.day] += _gb(line)
    return out


def _rate(lines: list[BilledUsage]) -> float:
    qty = sum(line.quantity for line in lines)
    return sum(line.cost for line in lines) / qty if qty > 0 else 0.0


def _baseline(r: Resource, gib: float) -> tuple[int, int]:
    """What gp3 includes: the larger baseline only when the inventory names the engine."""
    engine = str(r.config.get("engine") or "") if r.in_inventory else ""
    size = float(r.config.get("allocatedStorageGiB") or gib)
    large_from = _LARGE_FROM_GIB.get(engine)
    if large_from is not None and size >= large_from:
        return GP3_LARGE_IOPS, GP3_LARGE_MIBPS
    return GP3_BASELINE_IOPS, GP3_BASELINE_MIBPS


def rds_piops_to_gp3(ctx: Context, resources: list[Resource]) -> Iterator[Candidate]:
    """R3b_rds_piops_gp3.

    io1 and io2 bill GB-months (``RDS:PIOPS-Storage``) and IOPS-months (``RDS:PIOPS``); gp3
    bills GB-months and only the IOPS above its baseline. With the highest IOPS of the
    window at or under the baseline:
    now   = IOPS now x the DB's own IOPS rate + GB now x its own GB rate (a month)
    after = GB now x its GB rate x (1 + GP3_GB_MARGIN)
    Without the inventory the engine is unknown and the baseline is 3,000 IOPS, which every
    engine and size gets. Multi-AZ DB clusters and SQL Server mirroring are not read.
    """
    found = _window(ctx)
    if found is None:
        return
    end, lines = found
    dbs: dict[tuple[str, str, str], list[tuple[str, BilledUsage]]] = defaultdict(list)
    for line in lines:
        kind = bare_usage_type(line.usage_type)
        if (kind in _RDS_IOPS or kind in _RDS_STORAGE) and ":cluster:" not in line.resource_id:
            dbs[(line.account_id, line.region_id, line.resource_id)].append((kind, line))
    for key, items in sorted(dbs.items()):
        iops_lines = [line for kind, line in items if kind in _RDS_IOPS]
        gb_lines = [line for kind, line in items if kind in _RDS_STORAGE]
        b = _billed(iops_lines, key)
        if not iops_lines or b.cost <= 0 or not _still_billed(b, end):
            continue
        iops = _per_day(iops_lines)
        peak, now_iops = round(max(iops.values())), round(iops[max(iops)])
        gbs = _per_day(gb_lines)
        gib = gbs[max(gbs)] if gbs else 0.0
        arn = key[2] if key[2].startswith("arn:") else None
        r = _billed_resource(ctx, b, "rds_instance", short_id(key[2]), arn)
        if ctx.settings.ignores(r.tags):
            continue
        baseline, mibps = _baseline(r, gib)
        if peak > baseline:
            continue
        iops_month = now_iops * _rate(iops_lines)
        gb_month = gib * _rate(gb_lines)
        cost_now = iops_month + gb_month
        cost_after = gb_month * (1 + GP3_GB_MARGIN)
        if cost_now - cost_after < MIN_SAVING_USD:
            continue
        volume, multi_az = _RDS_IOPS[next(k for k, _ in items if k in _RDS_IOPS)]
        notes = ["throughput_not_on_bill"]
        confidence = _confidence(len(b.days), notes)
        latency: dict[str, Any] = (
            {"factor": "lower_latency_lost", "points": 15}
            if volume == "io2"
            else {"factor": "latency_less_steady", "points": 5}
        )
        db = r.resource_id
        region = _region_args(r)
        yield Candidate(
            rule_id="R3b_rds_piops_gp3",
            rule_version=1,
            type="rds_storage_to_gp3",
            resource=r,
            title=f"Move database {db} from {volume} to gp3 storage: its {peak:,} IOPS are "
            "included in gp3",
            current_config={"storageType": volume, "iops": now_iops,
                            "allocatedStorageGiB": round(gib), "multiAz": multi_az},
            recommended_config={"storageType": "gp3"},
            cost_now=cost_now,
            cost_after=cost_after,
            basis="effective_rate",
            effort="S",
            reversibility="reversible",
            confidence=confidence,
            confidence_notes=notes,
            risk_factors=[*env_factor(r.tags),
                          {"factor": "throughput_unchecked", "points": 15}, latency],
            evidence=[
                {"kind": "volumeType", "value": volume},
                {"kind": "provisionedIops", "value": peak, "days": WINDOW_DAYS},
                {"kind": "gp3IncludedIops", "value": baseline},
                {"kind": "iopsUsdMonth", "value": round(iops_month, 2)},
                *_evidence(b, end),
            ],
            rule_config={"windowDays": WINDOW_DAYS, "gp3BaselineIops": baseline,
                         "gp3GbMargin": GP3_GB_MARGIN},
            console_steps=[
                "Open the database in the AWS console. On the Monitoring tab, check that "
                f"Read IOPS plus Write IOPS stays under {baseline:,} and Read throughput plus "
                f"Write throughput under {mibps} MiB/s at the busiest times.",
                "Choose Modify. Under Storage, set Storage type to General Purpose SSD (gp3). "
                "If gp3 is not offered, stop here: it is not available for this database.",
                "Choose Continue, pick when to apply it, and choose Modify DB instance.",
                "Watch read and write latency on the Monitoring tab for a few days.",
            ],
            fix={
                "steps": [
                    _cli("aws", "rds", "describe-valid-db-instance-modifications",
                         "--db-instance-identifier", db, "--query",
                         "ValidDBInstanceModificationsMessage.Storage[].StorageType", *region),
                    _cli("aws", "rds", "modify-db-instance", "--db-instance-identifier", db,
                         "--storage-type", "gp3", "--apply-immediately", *region),
                ],
                "rollback": [
                    _cli("aws", "rds", "modify-db-instance", "--db-instance-identifier", db,
                         "--storage-type", volume, "--iops", str(now_iops),
                         "--apply-immediately", *region),
                ],
                "notes": f"gp3 includes {baseline:,} IOPS and {mibps} MiB/s at this size, so no "
                "IOPS are bought. The bill does not show the database's disk throughput: "
                "check it in CloudWatch first. Go ahead only if the first command lists gp3. "
                "The database stays available while the storage changes, but the change uses "
                "some of its disk capacity and can take several hours; the next storage "
                "change is possible after six hours.",
            },
        )  # fmt: skip


# The AWS rules of this module, in evaluation order (analysis/registry.py; ADR-018).
RULE_SPECS: tuple[RuleSpec, ...] = (
    RuleSpec(
        id="R3b",
        provider="aws",
        rule_ids=("R3b_rds_piops_gp3",),
        resource_types=frozenset({"rds_instance"}),
        version=1,
        evaluate=rds_piops_to_gp3,
    ),
    RuleSpec(
        id="R14",
        provider="aws",
        rule_ids=("R14_s3_ia_reads", "R14_s3_int_frequent"),
        resource_types=frozenset({"s3_bucket"}),
        version=1,
        evaluate=s3_storage_classes,
    ),
)
