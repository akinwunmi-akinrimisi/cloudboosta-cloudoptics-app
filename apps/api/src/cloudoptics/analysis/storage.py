"""Billing-only storage rules (PRD v2 4c, ADR-031): S3 storage classes and RDS io1/io2.

They read the per-resource CUR lines in ``cost_resource_daily`` (``analysis/billing.py``
loads them) and nothing else, so they work before any inventory scan:

- R14 ``R14_s3_ia_reads``: a bucket in S3 Standard-IA, One Zone-IA or Glacier Instant
  Retrieval whose retrieval and early-delete fees make it cost more than S3 Standard would.
- R14 ``R14_s3_int_frequent``: a bucket in S3 Intelligent-Tiering whose data, old enough
  to have moved, never left the Frequent Access tier, so the monitoring fee bought nothing.
- R3b ``R3b_rds_piops_gp3``: an RDS DB instance on io1 or io2 whose provisioned IOPS fit
  inside what gp3 includes at no charge.

Savings are at the tenant's own rate (``effective_rate``) over the 30 days up to the newest
bill day of the resource's own account, and each rule fails closed: when the bill cannot
support the conclusion, nothing is recommended. What a resource has now (GB, objects, IOPS,
the value a rollback puts back) is read from its account's newest complete bill day
(``complete_day``): the newest day is still filling. The S3 rules also count the one-off
cost of moving the objects already in the class and recommend only when the saving pays it
back within MAX_PAYBACK_MONTHS. Money is not rounded here: the store rounds it once, and
the page formats it. Formulas,
assumptions and sources: docs/adr/031-more-savings-rules-from-the-bill.md.
"""

from __future__ import annotations

import calendar
import json
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from cloudoptics.analysis.billing import (
    HIGH_CONFIDENCE_DAYS,
    HISTORY_DAYS,
    STILL_BILLED_DAYS,
    WINDOW_DAYS,
    _Billed,
    _billed_resource,
    _confidence,
    _evidence,
    _window,
    bare_usage_type,
    complete_day,
    newest_days,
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
# Infrequent-access classes with instant reads (S3 usage-type table, read 25 Dec 2026), and
# their names in the S3 API (Batch Operations ``MatchAnyStorageClass``).
_IA_CLASSES = {
    "SIA": "S3 Standard-IA",
    "ZIA": "S3 One Zone-IA",
    "GIR": "S3 Glacier Instant Retrieval",
}
_API_CLASS = {"SIA": "STANDARD_IA", "ZIA": "ONEZONE_IA", "GIR": "GLACIER_IR"}
_IA_STORAGE = {f"TimedStorage-{c}-{s}": c for c in _IA_CLASSES for s in ("ByteHrs", "SmObjects")}
_IA_RETRIEVAL = {f"Retrieval-{c}": c for c in _IA_CLASSES}
_IA_EARLY_DELETE = {f"EarlyDelete-{c}{s}": c for c in _IA_CLASSES for s in ("", "-SmObjects")}
_IA_FEES = {**_IA_RETRIEVAL, **_IA_EARLY_DELETE}
_STANDARD = "TimedStorage-ByteHrs"
_INT_FREQUENT = "TimedStorage-INT-FA-ByteHrs"
_INT_LOWER = {f"TimedStorage-INT-{t}-ByteHrs" for t in ("IA", "AIA", "AA", "DAA")}
_INT_MONITORING = "Monitoring-Automation-INT"
# R14_s3_int_frequent: data billed on the newest day may be at most this many times the data
# billed 32 days before. More means much of it is new and may still move to a cheaper tier.
INT_GROWTH_LIMIT = 2.0
# R14_s3_ia_reads: reads must be a habit, not one export or one backfill. Retrieval or
# early-delete fees on at least MIN_FEE_DAYS distinct days, in at least MIN_FEE_WEEKS of the
# window's four weeks (days 1-7, 8-14, 15-21 and 22-30), and the saving must hold without
# the costliest day.
MIN_FEE_DAYS = 4
MIN_FEE_WEEKS = 3
# Moving the objects already in a class is a one-off cost; recommend only when the monthly
# saving pays it back within this many months.
MAX_PAYBACK_MONTHS = 6.0
# One-off prices, the highest in any Region (AmazonS3 Price List 20261214230727, all 37
# Regions: tests/fixtures/pricing/rules_4c_prices.json): a COPY request (Requests-Tier1,
# sa-east-1), Batch Operations per object and per job (the same in every Region), and
# retrieval per GB read.
COPY_REQUEST_USD = 0.000007
BATCH_OBJECT_USD = 0.000001
BATCH_JOB_USD = 0.25
RETRIEVAL_USD_GB = {"SIA": 0.01, "ZIA": 0.01, "GIR": 0.03}
# Minimum storage duration in months (30, 30 and 90 days): an object copied over itself
# sooner pays the rest. Upper bound: all of it, for every GB.
MIN_DURATION_MONTHS = {"SIA": 1.0, "ZIA": 1.0, "GIR": 3.0}
# These classes bill an object under 128 KiB as 128 KiB, so billed GB x 8,192 (1 GiB /
# 128 KiB) bounds the number of objects to copy.
OBJECTS_PER_GB_BOUND = 8192
# Intelligent-Tiering does not monitor objects under 128 KiB (no fee, nothing to save): the
# copy leaves them where they are.
INT_MONITORED_FROM_BYTES = 128 * 1024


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


def _buckets(lines: list[BilledUsage]) -> dict[tuple[str, str, str], _Bucket]:
    buckets: dict[tuple[str, str, str], _Bucket] = defaultdict(_Bucket)
    for line in lines:
        if line.service_code == S3:
            key = (line.account_id, line.region_id, line.resource_id)
            buckets[key].lines.append((bare_usage_type(line.usage_type), line))
    return buckets


def _s3(ctx: Context) -> tuple[dict[str, date], dict[tuple[str, str, str], _Bucket]] | None:
    found = _window(ctx)
    if found is None:
        return None
    ends, lines = found
    return ends, _buckets(lines)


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


def _gb(line: BilledUsage) -> float:
    """A day's GB-month quantity as GB: the day's share is 1 / days in its month."""
    return line.quantity * calendar.monthrange(line.day.year, line.day.month)[1]


def _average_gb(lines: list[BilledUsage]) -> float:
    """The average GB stored over the days billed."""
    by_day: dict[date, float] = defaultdict(float)
    for line in lines:
        by_day[line.day] += _gb(line)
    return sum(by_day.values()) / len(by_day) if by_day else 0.0


def _standard_gb(bucket: _Bucket, complete: date) -> float:
    """The bucket's own S3 Standard GB on the complete day. Stored with the recommendation
    (``standardGb``): the verification counts the bucket moved only when its Standard data
    grew by what left the class, so data deleted instead is not a fix (review of #224,
    round 3: S2)."""
    return sum(_gb(line) for line in bucket.of(_STANDARD) if line.day == complete)


# The object list the copy job generates is written here, in the bucket itself, so it can
# be reviewed before the job runs (S3ManifestOutputLocation, read 25 Dec 2026).
MANIFEST_PREFIX = "cloudoptics-batch-manifest"


def _batch_copy(name: str, account: str, region: list[str], classes: list[str],
                larger_than: int | None = None) -> str:  # fmt: skip
    """An S3 Batch Operations job that copies, in place and to S3 Standard, only the
    bucket's objects in ``classes`` (a generated object list filtered on storage class).
    The list is written out (``EnableManifestOutput``) and the job waits in Suspended until
    a person confirms it (``--confirmation-required``): review the list, then run it."""
    bucket = f"arn:aws:s3:::{name}"
    criteria: dict[str, Any] = {"MatchAnyStorageClass": classes}
    if larger_than is not None:
        criteria["ObjectSizeGreaterThanBytes"] = larger_than
    operation = {"S3PutObjectCopy": {"TargetResource": bucket, "StorageClass": "STANDARD"}}
    generator = {
        "S3JobManifestGenerator": {
            "SourceBucket": bucket,
            "ExpectedBucketOwner": account,
            "EnableManifestOutput": True,
            "ManifestOutputLocation": {
                "Bucket": bucket,
                "ManifestPrefix": MANIFEST_PREFIX,
                "ManifestFormat": "S3InventoryReport_CSV_20211130",
                "ExpectedManifestBucketOwner": account,
            },
            "Filter": criteria,
        }
    }
    report = {"Bucket": bucket, "Prefix": "cloudoptics-batch-report", "Enabled": True,
              "Format": "Report_CSV_20180820", "ReportScope": "FailedTasksOnly"}  # fmt: skip
    return _cli(
        "aws", "s3control", "create-job", "--account-id", account,
        "--operation", json.dumps(operation, separators=(",", ":")),
        "--manifest-generator", json.dumps(generator, separators=(",", ":")),
        "--report", json.dumps(report, separators=(",", ":")),
        "--priority", "10", "--role-arn", "<batch-operations-role-arn>",
        "--confirmation-required", *region,
    )  # fmt: skip


def _s3_fix(r: Resource, from_class: str, copy: str, rule_id: str) -> dict[str, Any]:
    """Check versioning, save and change the lifecycle rules, create the copy job, review
    its object list, then confirm it. Each rule saves to its own file, so applying both S3
    rules to one bucket keeps the original rules (review of #224, round 2: S5)."""
    name = r.resource_id
    saved = f"{name}-{rule_id}-lifecycle.json"
    new = f"{name}-{rule_id}-lifecycle-new.json"
    region = _region_args(r)
    job = ["--account-id", r.account_id, "--job-id", "<job-id>"]
    return {
        "steps": [
            _cli("aws", "s3api", "get-bucket-versioning", "--bucket", name),
            _cli("aws", "s3api", "get-bucket-lifecycle-configuration", "--bucket", name)
            + f" > {saved}",
            _cli("aws", "s3api", "put-bucket-lifecycle-configuration", "--bucket", name,
                 "--lifecycle-configuration", f"file://{new}"),
            copy,
            _cli("aws", "s3control", "describe-job", *job, "--query",
                 "Job.[Status,ProgressSummary.TotalNumberOfTasks,"
                 "GeneratedManifestDescriptor.Location.ObjectArn]", *region),
            _cli("aws", "s3control", "update-job-status", *job, "--requested-job-status",
                 "Ready", *region),
        ],
        "rollback": [
            _cli("aws", "s3api", "put-bucket-lifecycle-configuration", "--bucket", name,
                 "--lifecycle-configuration", f"file://{saved}"),
        ],
        "notes": "The first command shows the bucket's versioning. If its Status is Enabled "
        "or Suspended, stop: this fix does not apply. Copying in place in a versioned "
        "bucket keeps every old copy as a noncurrent version, billed in its old class, and "
        "the bill does not show versioning. With no Status the bucket was never versioned: "
        f"go on. The second command saves the bucket's lifecycle rules to {saved}. Copy it "
        f"to {new} without the transition to {from_class}, then put it back with the third "
        "command. If your application uploads straight into "
        f"{from_class}, change its upload setting to S3 Standard too. If the bucket has a "
        "no-lifecycle-configuration error at the second step, the objects were uploaded "
        "straight into that class: skip to the upload setting. The fourth command creates "
        f"an S3 Batch Operations job that copies only the objects in {from_class} back to "
        "S3 Standard, in place; objects in other classes are not touched. It prints the "
        "job ID: put it in the last two commands. The job does not start by itself: it "
        "writes the list of objects it will copy under "
        f"{MANIFEST_PREFIX}/ and waits. Run the fifth command to see how many objects that "
        "is and where the list is, and read the list. Only then run the last command to "
        "start the job (a job left unconfirmed for 30 days fails). The job needs an IAM "
        "role that S3 Batch Operations can assume with, as in AWS's example for copying: "
        "s3:GetObject, s3:GetObjectAcl, s3:GetObjectTagging and s3:ListBucket on the "
        "bucket and its objects; s3:PutObject, s3:PutObjectAcl and s3:PutObjectTagging on "
        "its objects (the copy, the list and the report are written there); "
        "s3:PutInventoryConfiguration to generate the list; and, for objects encrypted "
        "with a KMS key, kms:Decrypt and kms:GenerateDataKey on that key. Batch Operations "
        "copies objects up to 5 GB: the report it writes under cloudoptics-batch-report/ "
        "lists any larger ones, to copy one by one with aws s3 cp. Mark the recommendation "
        "done once the job has run (the fifth command shows its status as Complete), not "
        "when you create it: Cloudoptics checks the bill for the move for 10 days from "
        "then.",
    }  # fmt: skip


_VERSIONING_STEP = (
    "Open the bucket in the S3 console and choose the Properties tab. If Bucket Versioning "
    "is Enabled or Suspended, stop: this fix does not apply (copying in place keeps every "
    "old copy as a billed noncurrent version)."
)
_REVIEW_STEP = (
    "In Batch Operations the job waits for you: open it, check the number of objects and "
    f"the object list it wrote under {MANIFEST_PREFIX}/, and only then choose Run job."
)
# The bill check reads the move for 10 days after the row is marked done (verification
# GROWTH_READ_FOR): marked done before the copy has run, a late copy is never verified.
_DONE_STEP = (
    "Choose Mark as done once the Batch Operations job's status is Complete, not when you "
    "create it: Cloudoptics checks the bill for the move for 10 days from then."
)


@dataclass
class _IaClass:
    """One infrequent-access class of a bucket that costs more than S3 Standard would."""

    stored: list[BilledUsage]
    fees: list[BilledUsage]
    cost_now: float
    cost_after: float
    fee_days: int


def _week(day: date, start: date) -> int:
    """The window's week of a day: 0 for days 1-7, 1 for 8-14, 2 for 15-21, 3 for 22-30."""
    return min(3, (day - start).days // 7)


def _ia_class(
    stored: list[BilledUsage], fees: list[BilledUsage], rate: float, start: date
) -> _IaClass | None:
    """The class, when its reads are a habit and it costs more than S3 Standard would."""
    fees_by_day: dict[date, float] = defaultdict(float)
    for line in fees:
        if line.cost > 0:
            fees_by_day[line.day] += line.cost
    if len(fees_by_day) < MIN_FEE_DAYS:
        return None  # reads on a few days only: a one-off, not a monthly cost
    if len({_week(day, start) for day in fees_by_day}) < MIN_FEE_WEEKS:
        return None  # a burst (a backfill, one export over a few days): not a habit
    cost_now = sum(line.cost for line in stored) + sum(line.cost for line in fees)
    cost_after = sum(line.quantity for line in stored) * rate
    if cost_now - cost_after - max(fees_by_day.values()) < MIN_SAVING_USD:
        return None  # no saving, or one that rests on one day's reads
    return _IaClass(stored, fees, cost_now, cost_after, len(fees_by_day))


def _ia_one_off(c: str, stored: list[BilledUsage], complete: date) -> float | None:
    """Upper bound on moving the class's objects to S3 Standard: its GB (and so its object
    bound) on the newest complete bill day. None when nothing is billed that day."""
    now = [line for line in stored if line.day == complete]
    if not now:
        return None
    gb = sum(_gb(line) for line in now)
    per_object = OBJECTS_PER_GB_BOUND * (COPY_REQUEST_USD + BATCH_OBJECT_USD)
    return gb * (RETRIEVAL_USD_GB[c] + _rate(stored) * MIN_DURATION_MONTHS[c] + per_object)


def s3_infrequent_reads(ctx: Context, resources: list[Resource]) -> Iterator[Candidate]:
    """R14_s3_ia_reads.

    Per class of the bucket (Standard-IA, One Zone-IA, Glacier Instant Retrieval):
    now   = storage in the class (``TimedStorage-<class>-ByteHrs`` and ``-SmObjects``)
            + retrieval (``Retrieval-<class>``) + early-delete fees (``EarlyDelete-<class>``)
    after = the same GB-months x the account and Region's own S3 Standard rate
    Standard has no retrieval fee, no minimum storage duration and no small-object minimum.
    Conservative: the small-object GB-months (objects under 128 KB billed as 128 KB) are
    priced in Standard although Standard bills their real size; the higher request prices
    of the class are not counted; the Standard rate is the average, not the marginal tier.
    A bucket billed on fewer days than the window is not scaled up to a month.
    A class is flagged only on its own: reads must be a habit (fees on at least
    MIN_FEE_DAYS distinct days, in at least MIN_FEE_WEEKS of the window's four weeks) and
    its saving at least MIN_SAVING_USD without its costliest day. Only the flagged classes
    are priced, saved and copied; confidence comes from the fewest fee days of a flagged
    class.
    One-off cost of moving the objects already there, an upper bound per flagged class: each
    GB read once (RETRIEVAL_USD_GB), the whole minimum duration (MIN_DURATION_MONTHS x the
    class's own rate), and per object (at most GB x OBJECTS_PER_GB_BOUND) a COPY request and
    a Batch Operations object, plus one job, with the GB of the newest complete bill day.
    Recommended only when the saving pays it back within MAX_PAYBACK_MONTHS.
    The bill does not show bucket versioning: the fix checks it first and stops for a
    versioned bucket (the evidence says it is unknown). The bucket's own S3 Standard GB of
    the complete day is stored (``standardGb``): the verification counts the data moved only
    when Standard grows by it.
    """
    found = _s3(ctx)
    if found is None:
        return
    ends, buckets = found
    rates = _standard_rates(buckets)
    for key, bucket in sorted(buckets.items()):
        end = ends[key[0]]
        start, complete = end - timedelta(days=WINDOW_DAYS - 1), complete_day(end)
        rate = rates.get(key[:2])
        if rate is None:
            continue  # no S3 Standard in this account and Region: the move cannot be priced
        flagged: dict[str, _IaClass] = {}
        for c in sorted(_IA_CLASSES):
            stored = [line for k, line in bucket.lines if _IA_STORAGE.get(k) == c]
            fees = [line for k, line in bucket.lines if _IA_FEES.get(k) == c]
            found_class = _ia_class(stored, fees, rate, start) if stored else None
            if found_class is not None and _still_billed(_billed(stored, key), end):
                flagged[c] = found_class
        if not flagged:
            continue
        cost_now = sum(x.cost_now for x in flagged.values())
        cost_after = sum(x.cost_after for x in flagged.values())
        saving = cost_now - cost_after
        moves = [_ia_one_off(c, x.stored, complete) for c, x in flagged.items()]
        if any(move is None for move in moves):
            continue  # nothing billed on the newest complete day: the GB to move is unknown
        one_off = BATCH_JOB_USD + sum(move for move in moves if move is not None)
        payback = one_off / saving
        if payback > MAX_PAYBACK_MONTHS:
            continue
        stored = [line for x in flagged.values() for line in x.stored]
        fees = [line for x in flagged.values() for line in x.fees]
        retrieval = sum(line.cost for line in fees if bare_usage_type(line.usage_type)
                        in _IA_RETRIEVAL)  # fmt: skip
        early = sum(line.cost for line in fees if bare_usage_type(line.usage_type)
                    in _IA_EARLY_DELETE)  # fmt: skip
        b = _billed(stored + fees, key)
        r = _billed_resource(ctx, b, "s3_bucket", key[2], None)
        if ctx.settings.ignores(r.tags):
            continue
        classes = sorted(flagged)
        names = ", ".join(_IA_CLASSES[c] for c in classes)
        notes = ["one_off_copy_cost"]
        fee_days = min(x.fee_days for x in flagged.values())
        confidence = _confidence(fee_days, notes)
        yield Candidate(
            rule_id="R14_s3_ia_reads",
            rule_version=1,
            type="s3_storage_class_to_standard",
            resource=r,
            title=f"Move bucket {key[2]} back to S3 Standard: reading it in {names} costs more "
            "than the storage saves",
            current_config={"storageClass": names, "averageGb": _average_gb(stored),
                            "retrievalUsd": retrieval, "earlyDeleteUsd": early,
                            "standardGb": _standard_gb(bucket, complete)},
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
                {"kind": "storedGb", "value": round(_average_gb(stored), 1)},
                {"kind": "retrievalUsd", "value": retrieval, "days": WINDOW_DAYS},
                {"kind": "earlyDeleteUsd", "value": early, "days": WINDOW_DAYS},
                {"kind": "feeDays", "value": fee_days, "days": WINDOW_DAYS},
                {"kind": "standardUsdGbMonth", "value": rate},
                {"kind": "oneOffUsd", "value": one_off},
                {"kind": "paybackMonths", "value": round(payback, 1)},
                {"kind": "bucketVersioning", "value": "unknown"},
                *_evidence(b, end),
            ],
            rule_config={"windowDays": WINDOW_DAYS, "minSavingUsd": MIN_SAVING_USD,
                         "minFeeDays": MIN_FEE_DAYS, "minFeeWeeks": MIN_FEE_WEEKS,
                         "maxPaybackMonths": MAX_PAYBACK_MONTHS},
            console_steps=[
                _VERSIONING_STEP,
                "On the Management tab, under Lifecycle rules, edit the rule that moves "
                f"objects to {names} and remove that transition (or limit it to data that is "
                "rarely read).",
                f"If your application uploads straight into {names}, change it to upload "
                "into S3 Standard.",
                "To bring back the objects already there, choose Batch Operations, then Create "
                "job. Generate the object list from this bucket, filtered to the storage class "
                f"{names} only, and save it; choose the Copy operation with storage class "
                "Standard and the same bucket as the destination. Each object is read once to "
                "do this.",
                _REVIEW_STEP,
                _DONE_STEP,
            ],
            fix=_s3_fix(r, names, _batch_copy(key[2], r.account_id, _region_args(r),
                                               [_API_CLASS[c] for c in classes]),
                        "R14_s3_ia_reads"),
        )  # fmt: skip


def s3_intelligent_tiering_frequent(ctx: Context, resources: list[Resource]) -> Iterator[Candidate]:
    """R14_s3_int_frequent.

    Intelligent-Tiering Frequent Access storage and requests cost the same as S3 Standard in
    every Region (Price List, 25 Dec 2026), so for data that never leaves Frequent Access
    the monitoring fee (``Monitoring-Automation-INT``, per object a month) is the whole
    difference: saving = that fee over the last 30 days.
    AWS moves an object to Infrequent Access after 30 days without access, so the rule
    reads HISTORY_DAYS of Intelligent-Tiering lines. Conditions (fail closed): Frequent
    Access billed on at least HIGH_CONFIDENCE_DAYS days of the window and within
    STILL_BILLED_DAYS of its end; no bytes in any lower tier over the whole history; and
    one test for age and growth: the Frequent Access data of the newest complete bill day
    (the newest day is still filling) at most INT_GROWTH_LIMIT times the anchor day's,
    WINDOW_DAYS + STILL_BILLED_DAYS before the newest bill day. Data with nothing billed on
    the anchor day counts as 0 GB there, so it fails: data younger than 30 days, or mostly
    added since, may still move to a cheaper tier. Nothing billed on the complete day:
    nothing is recommended.
    One-off cost: a COPY request and a Batch Operations object for each monitored object
    (objects of 128 KiB or more; the monitoring quantity of the newest complete day counts
    them), plus one job; the fee must pay it back within MAX_PAYBACK_MONTHS.
    The bill does not show bucket versioning: the fix checks it first and stops for a
    versioned bucket. The bucket's own S3 Standard GB of the complete day is stored
    (``standardGb``), as for R14_s3_ia_reads.
    """
    if not ctx.billing:
        return
    ends = newest_days(ctx)
    for key, bucket in sorted(_buckets(ctx.billing).items()):
        end = ends[key[0]]
        start, complete = end - timedelta(days=WINDOW_DAYS - 1), complete_day(end)
        anchor = end - timedelta(days=WINDOW_DAYS + STILL_BILLED_DAYS)
        frequent = [line for line in bucket.of(_INT_FREQUENT) if line.quantity > 0]
        fees = [line for line in bucket.of(_INT_MONITORING) if line.day >= start]
        if not frequent or not fees:
            continue
        lower = sum(line.quantity for line in bucket.of(_INT_LOWER))
        if lower > 0:
            continue  # data is moving to cheaper tiers: the fee is buying something
        by_day: dict[date, float] = defaultdict(float)
        for line in frequent:
            by_day[line.day] += _gb(line)
        in_window = [line for line in frequent if line.day >= start]
        if len({line.day for line in in_window}) < HIGH_CONFIDENCE_DAYS:
            continue  # gaps: the data now may be newer than it looks
        if max(by_day) < end - timedelta(STILL_BILLED_DAYS) or complete not in by_day:
            continue  # moved already, or the data of the complete day is not known
        # Age and growth in one test. Nothing on the anchor day is 0 GB, so data younger
        # than 30 days fails it as surely as data that grew more than INT_GROWTH_LIMIT.
        if by_day[complete] > INT_GROWTH_LIMIT * by_day.get(anchor, 0.0):
            continue
        fee = sum(line.cost for line in fees)
        if fee < MIN_SAVING_USD:
            continue
        monitored = [line for line in fees if line.day == complete]
        if not monitored:
            continue  # the number of objects to copy is not known
        objects = sum(_gb(line) for line in monitored)
        one_off = BATCH_JOB_USD + objects * (COPY_REQUEST_USD + BATCH_OBJECT_USD)
        payback = one_off / fee
        if payback > MAX_PAYBACK_MONTHS:
            continue
        b = _billed(in_window + fees, key)
        r = _billed_resource(ctx, b, "s3_bucket", key[2], None)
        if ctx.settings.ignores(r.tags):
            continue
        storage_cost = sum(line.cost for line in in_window)
        name = key[2]
        yield Candidate(
            rule_id="R14_s3_int_frequent",
            rule_version=1,
            type="s3_intelligent_tiering_to_standard",
            resource=r,
            title=f"Move bucket {name} from S3 Intelligent-Tiering to S3 Standard: none of its "
            f"data moved to a cheaper tier in {(end - anchor).days} days",
            current_config={"storageClass": "INTELLIGENT_TIERING", "monitoringUsd": fee,
                            "averageGb": _average_gb(in_window),
                            "standardGb": _standard_gb(bucket, complete)},
            recommended_config={"storageClass": "STANDARD"},
            cost_now=storage_cost + fee,
            cost_after=storage_cost,
            basis="effective_rate",
            effort="S",
            reversibility="reversible",
            confidence="medium",
            confidence_notes=["access_pattern_may_change", "one_off_copy_cost"],
            risk_factors=[*env_factor(r.tags), {"factor": "loses_automatic_tiering", "points": 10}],
            evidence=[
                {"kind": "monitoringUsd", "value": fee, "days": WINDOW_DAYS},
                {"kind": "lowerTierGb", "value": 0, "days": (end - anchor).days},
                {"kind": "storedGb", "value": round(_average_gb(in_window), 1)},
                {"kind": "monitoredObjects", "value": round(objects)},
                {"kind": "oneOffUsd", "value": one_off},
                {"kind": "paybackMonths", "value": round(payback, 1)},
                {"kind": "bucketVersioning", "value": "unknown"},
                *_evidence(b, end),
            ],
            rule_config={"windowDays": WINDOW_DAYS, "minSavingUsd": MIN_SAVING_USD,
                         "growthLimit": INT_GROWTH_LIMIT, "historyDays": HISTORY_DAYS,
                         "maxPaybackMonths": MAX_PAYBACK_MONTHS},
            console_steps=[
                _VERSIONING_STEP,
                "On the Management tab, under Lifecycle rules, remove the transition to "
                "Intelligent-Tiering, and change any upload that asks for Intelligent-Tiering "
                "to S3 Standard.",
                "To move the objects already there, choose Batch Operations, then Create job. "
                "Generate the object list from this bucket, filtered to the storage class "
                "Intelligent-Tiering and objects larger than 128 KB, and save it; choose the "
                "Copy operation with storage class Standard and the same bucket as the "
                "destination.",
                _REVIEW_STEP,
                _DONE_STEP,
            ],
            fix=_s3_fix(r, "S3 Intelligent-Tiering",
                        _batch_copy(name, r.account_id, _region_args(r), ["INTELLIGENT_TIERING"],
                                    INT_MONITORED_FROM_BYTES - 1),
                        "R14_s3_int_frequent"),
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


# IOPS and GiB are whole numbers: a complete day whose quantity differs from the day before's
# by half a unit or more was billed for two settings (made that day, or changed during it),
# and reads as a blend the database never had (review of #224, round 3: S1).
STEADY_WITHIN = 0.5


def _steady(by_day: dict[date, float], day: date) -> bool:
    """The day's IOPS (or GB) equal the day before's: one setting all day."""
    before = by_day.get(day - timedelta(days=1))
    return before is not None and abs(by_day[day] - before) < STEADY_WITHIN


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
    IOPS now and GB now are those of the newest complete bill day (the newest is still
    filling); with nothing billed that day, nothing is recommended. They must equal the day
    before's (STEADY_WITHIN): a database made, or its IOPS or storage changed, on the
    complete day is billed a blend of two settings, so nothing is recommended until a
    whole day shows one. The rates are the
    window's, so a database whose volume type or deployment changed in the window (io1 to
    io2, Multi-AZ to Single-AZ) is left alone: its rates would be partly ones it no longer
    pays.
    """
    found = _window(ctx)
    if found is None:
        return
    ends, lines = found
    dbs: dict[tuple[str, str, str], list[tuple[str, BilledUsage]]] = defaultdict(list)
    for line in lines:
        kind = bare_usage_type(line.usage_type)
        if (kind in _RDS_IOPS or kind in _RDS_STORAGE) and ":cluster:" not in line.resource_id:
            dbs[(line.account_id, line.region_id, line.resource_id)].append((kind, line))
    for key, items in sorted(dbs.items()):
        end = ends[key[0]]
        complete = complete_day(end)
        iops_lines = [line for kind, line in items if kind in _RDS_IOPS]
        gb_lines = [line for kind, line in items if kind in _RDS_STORAGE]
        b = _billed(iops_lines, key)
        if not iops_lines or b.cost <= 0 or not _still_billed(b, end):
            continue
        kinds = {_RDS_IOPS[k] for k, _ in items if k in _RDS_IOPS}
        if len(kinds) > 1 or {_RDS_STORAGE[k] for k, _ in items if k in _RDS_STORAGE} - kinds:
            continue  # the volume type or deployment changed in the window
        [(volume, multi_az)] = kinds
        iops, gbs = _per_day(iops_lines), _per_day(gb_lines)
        if complete not in iops or complete not in gbs:
            continue  # what the database has now is not known
        if not (_steady(iops, complete) and _steady(gbs, complete)):
            continue  # made, or its IOPS or storage changed, on the complete day: a blend
        peak, now_iops, gib = round(max(iops.values())), round(iops[complete]), gbs[complete]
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
            title=f"Move database {db} from {volume} to gp3 storage: its {peak:,} provisioned "
            "IOPS are included in gp3",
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
                {"kind": "iopsUsdMonth", "value": iops_month},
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
