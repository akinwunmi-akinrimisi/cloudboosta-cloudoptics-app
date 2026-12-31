"""Billing-only rules, second set (PRD v2 4c, ADR-031 candidates C1 to C4 and C6).

They read the per-resource CUR lines in ``cost_resource_daily`` (``analysis/billing.py``
loads them):

- R3c ``R3c_ebs_io1_gp3``: an EBS io1 volume moved to gp3 with the same IOPS and the most
  throughput io1 gives at that IOPS. The one rule here that also needs the inventory: the
  scan must show Multi-Attach off, because a Multi-Attach volume cannot change to gp3.
- R17 ``R17_dynamodb_standard_ia``: a DynamoDB Standard table whose storage saving in
  Standard-IA is larger than what its reads and writes would cost on top.
- R19 ``R19_idle_kinesis_stream``: a Kinesis data stream billed by the shard or stream hour
  with nothing written to it for 30 days.
- R20 ``R20_idle_client_vpn``: a Client VPN endpoint billed for subnet associations with no
  connection hour for 30 days.
- R22 ``R22_unused_capacity_reservation``: an On-Demand Capacity Reservation that nothing ran
  in, for every reserved hour of the last 30 days.
- R16 ``R16_lambda_provisioned_idle`` (candidate C7): Lambda provisioned concurrency billed
  for the whole 30 days that served no request.

C5 (Route 53 Resolver endpoints) is not built: the bill does not show which endpoint a DNS
query went through. Each rule fails closed: when the bill cannot support the conclusion,
nothing is recommended. Savings are at the tenant's own rates over the 30 days up to the
newest bill day (R3c prices gp3 at the Region's list price). The rules that claim something
went unused for 30 days, or that weigh a month of use (R16, R17, R19, R20, R22), need the
resource billed since the window's first day; none of the changes has a one-off charge.
Money is not rounded here, in the evidence either: the store rounds the saving once and
the web rounds for display. Formulas, assumptions and sources:
docs/adr/031-more-savings-rules-from-the-bill.md.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Iterator
from datetime import date
from typing import Any

from cloudoptics.analysis.billing import (
    STILL_BILLED_DAYS,
    WINDOW_DAYS,
    _Billed,
    _billed_resource,
    _confidence,
    _evidence,
    _whole_window,
    _window,
    bare_usage_type,
    complete_day,
    short_id,
)
from cloudoptics.analysis.pricing import HOURS_PER_MONTH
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
from cloudoptics.analysis.storage import (
    GP3_BASELINE_IOPS,
    GP3_BASELINE_MIBPS,
    MIN_SAVING_USD,
    _billed,
    _per_day,
    _rate,
    _still_billed,
)

Key = tuple[str, str, str]  # account, Region, resource


def _hourly(b: _Billed) -> float:
    """The hourly charge billed: cost / (days billed x 24). A partly billed first day lowers
    the rate, which under-states the saving (as R10 and R15)."""
    return b.cost / (24 * len(b.days))


# --- R3c: EBS io1 to gp3 ---------------------------------------------------------------------

_IO1_GB = "EBS:VolumeUsage.piops"
_IO1_IOPS = "EBS:VolumeP-IOPS.piops"
# io1 throughput (Amazon EBS Provisioned IOPS SSD volumes, read 25 Dec 2026): 0.25 MiB/s per
# IOPS up to 500 MiB/s at up to 32,000 IOPS; above that 16 KiB per IOPS, up to 1,000 MiB/s
# at 64,000 IOPS. gp3 allows up to 80,000 IOPS, 500 IOPS per GiB, 2,000 MiB/s and 0.25 MiB/s
# per IOPS (General Purpose SSD volumes, same date), so every io1 volume fits in gp3.
IO1_MIBPS_PER_IOPS = 0.25
IO1_MIBPS_UP_TO_32K = 500
IO1_HIGH_IOPS_FROM = 32_000
IO1_KIB_PER_IOPS_ABOVE = 16
_GP3_PRICES = ("ebs_gp3_gb_month", "ebs_gp3_iops_month", "ebs_gp3_throughput_month")


def io1_throughput(iops: float) -> float:
    """The most throughput (MiB/s) an io1 volume with this many IOPS gives."""
    if iops <= IO1_HIGH_IOPS_FROM:
        return min(IO1_MIBPS_UP_TO_32K, iops * IO1_MIBPS_PER_IOPS)
    return iops * IO1_KIB_PER_IOPS_ABOVE / 1024


def ebs_io1_to_gp3(ctx: Context, resources: list[Resource]) -> Iterator[Candidate]:
    """R3c_ebs_io1_gp3.

    io1 bills GB-months (``EBS:VolumeUsage.piops``) and IOPS-months (``EBS:VolumeP-IOPS
    .piops``); gp3 bills GB-months plus the IOPS above 3,000 and the MiB/s above 125. gp3 is
    set to the volume's IOPS (at least 3,000) and to io1's throughput at that IOPS (at least
    125 MiB/s), so nothing is given up on paper; gp3 delivers it 99% of the time where io1
    does 99.9% (risk factor).
    now   = GB x the volume's own io1 GB rate + IOPS x its own IOPS rate (a month)
    after = GB x gp3 GB + (gp3 IOPS - 3,000) x gp3 IOPS + (gp3 MiB/s - 125) x gp3 MiB/s
    with GB and IOPS from the newest complete bill day (``complete_day``: the newest is still
    filling), and gp3 at the Region's list price (none for the Region: nothing). Fails closed
    unless the inventory scan shows the volume is io1 with Multi-Attach off (Multi-Attach
    volumes can only change between io1, io2 and io2a) and the same IOPS as the bill's newest
    complete day (otherwise it changed since, and the gp3 settings and the rollback built from
    the bill would be wrong), and when that day has no line for the volume. A volume billed
    for fewer days gets a lower confidence, not a different saving: the change is priced
    from rates, not from a month of use, and modifying a volume has no charge of its own.
    """
    found = _window(ctx)
    if found is None:
        return
    ends, lines = found
    volumes: dict[Key, list[tuple[str, BilledUsage]]] = defaultdict(list)
    for line in lines:
        kind = bare_usage_type(line.usage_type)
        if line.service_code == "AmazonEC2" and kind in (_IO1_GB, _IO1_IOPS):
            key = (line.account_id, line.region_id, short_id(line.resource_id))
            volumes[key].append((kind, line))
    for key, items in sorted(volumes.items()):
        end = ends[key[0]]
        gb_lines = [line for kind, line in items if kind == _IO1_GB]
        iops_lines = [line for kind, line in items if kind == _IO1_IOPS]
        b = _billed(gb_lines + iops_lines, key)
        if not gb_lines or not iops_lines or b.cost <= 0 or not _still_billed(b, end):
            continue
        r = _billed_resource(ctx, b, "ebs_volume", key[2], None)
        if not r.in_inventory or r.config.get("volumeType") != "io1":
            continue  # not scanned, or changed since the bill
        if r.config.get("multiAttachEnabled") is not False:
            continue  # Multi-Attach on, or a scan from before it was recorded
        if ctx.settings.ignores(r.tags):
            continue
        prices = [ctx.prices.list_prices.get((r.region_id, item)) for item in _GP3_PRICES]
        if None in prices:
            continue  # no gp3 list price for the Region
        gb_price, iops_price, mibps_price = (float(p or 0) for p in prices)
        gbs, iops_by_day = _per_day(gb_lines), _per_day(iops_lines)
        complete = complete_day(end)
        if complete not in gbs or complete not in iops_by_day:
            continue  # what the volume has now is not known
        gib, iops = gbs[complete], round(iops_by_day[complete])
        scanned = r.config.get("iops")
        if scanned is None or round(float(scanned)) != iops:
            continue  # the scan shows other IOPS: changed since the newest complete bill day
        gp3_iops = max(GP3_BASELINE_IOPS, iops)
        gp3_mibps = max(GP3_BASELINE_MIBPS, math.ceil(io1_throughput(iops)))
        iops_month = iops * _rate(iops_lines)
        cost_now = gib * _rate(gb_lines) + iops_month
        cost_after = (
            gib * gb_price
            + (gp3_iops - GP3_BASELINE_IOPS) * iops_price
            + (gp3_mibps - GP3_BASELINE_MIBPS) * mibps_price
        )
        if cost_now - cost_after < MIN_SAVING_USD:
            continue
        notes = ["gp3_list_price"]
        confidence = _confidence(len(b.days), notes)
        vol = r.resource_id
        region = _region_args(r)
        yield Candidate(
            rule_id="R3c_ebs_io1_gp3",
            rule_version=1,
            type="modify_volume_io1_gp3",
            resource=r,
            title=f"Change volume {vol} from io1 to gp3 with the same {iops:,} IOPS",
            current_config={"volumeType": "io1", "iops": iops, "sizeGiB": round(gib),
                            "multiAttachEnabled": False},
            recommended_config={"volumeType": "gp3", "iops": gp3_iops, "throughput": gp3_mibps},
            cost_now=cost_now,
            cost_after=cost_after,
            basis="effective_rate",
            effort="S",
            reversibility="reversible",
            confidence=confidence,
            confidence_notes=notes,
            risk_factors=[*env_factor(r.tags), {"factor": "performance_99_percent", "points": 10}],
            evidence=[
                {"kind": "volumeType", "value": "io1"},
                {"kind": "volumeIops", "value": iops},
                {"kind": "volumeGib", "value": round(gib)},
                {"kind": "gp3Throughput", "value": gp3_mibps},
                {"kind": "iopsUsdMonth", "value": iops_month},
                *_evidence(b, end),
            ],
            rule_config={"windowDays": WINDOW_DAYS, "minSavingUsd": MIN_SAVING_USD,
                         "gp3BaselineIops": GP3_BASELINE_IOPS,
                         "gp3BaselineMibps": GP3_BASELINE_MIBPS},
            console_steps=[
                "Open the volume in the EC2 console (Elastic Block Store, Volumes) and check "
                "that Multi-Attach is off. If it is on, stop here: gp3 is not possible.",
                "Choose Actions, then Modify volume.",
                f"Set Volume type to General Purpose SSD (gp3), IOPS to {gp3_iops:,} and "
                f"Throughput to {gp3_mibps}, then choose Modify.",
                "Watch the volume's read and write latency in CloudWatch for a few days.",
            ],
            fix={
                "steps": [
                    _cli("aws", "ec2", "describe-volumes", "--volume-ids", vol, "--query",
                         "Volumes[0].[VolumeType,Iops,MultiAttachEnabled]", *region),
                    _cli("aws", "ec2", "modify-volume", "--volume-id", vol, "--volume-type",
                         "gp3", "--iops", str(gp3_iops), "--throughput", str(gp3_mibps),
                         *region),
                ],
                "rollback": [
                    _cli("aws", "ec2", "modify-volume", "--volume-id", vol, "--volume-type",
                         "io1", "--iops", str(iops), *region),
                ],
                "notes": "Go ahead only if the first command shows io1 and false (Multi-Attach "
                f"off). gp3 keeps the volume's {iops:,} IOPS and gets {gp3_mibps} MiB/s, the "
                "most io1 gives at that IOPS; it delivers them 99% of the time where io1 does "
                "99.9%. The volume stays attached and usable while it changes; the change "
                "cannot be cancelled once made, and a volume can be modified up to four times "
                "in 24 hours. Modifying has no charge of its own. gp3 is priced at the AWS "
                "list price for the Region: with a discount the saving is larger.",
            },
        )  # fmt: skip


# --- R17: DynamoDB Standard to Standard-IA ----------------------------------------------------

DYNAMODB = "AmazonDynamoDB"
_DDB_STORAGE = "TimedStorage-ByteHrs"
DYNAMODB_THROUGHPUT = (
    "ReadRequestUnits",
    "WriteRequestUnits",
    "ReadCapacityUnit-Hrs",
    "WriteCapacityUnit-Hrs",
    "ReplWriteRequestUnits",
    "ReplWriteCapacityUnit-Hrs",
)
# Standard-IA price / Standard price, the highest of every Region (AmazonDynamoDB Price List
# 20261210175451, tests/fixtures/pricing/rules_4c2_prices.json): storage 0.4000059
# (af-south-1), reads and writes 1.2581 (ap-east-1, eu-central-2). Rounded up, so the
# after-cost is never under-stated.
IA_STORAGE_RATIO = 0.401
IA_THROUGHPUT_RATIO = 1.26
# Usage types billed to a table whose price does not depend on its class: the AmazonDynamoDB
# Price List (version 20261210175451, every Region) has no ``IA-`` twin for them, so a
# Standard-IA table bills them as a Standard one does (backups, point-in-time recovery,
# restores, exports, imports, Streams reads, change data capture to Kinesis and Elastic Views).
DYNAMODB_SAME_IN_BOTH = frozenset(
    {
        "TimedBackupStorage-ByteHrs",
        "TimedPITRStorage-ByteHrs",
        "RestoreDataSize-Bytes",
        "ExportDataSize-Bytes",
        "IncrementalExportDataSize-Bytes",
        "ImportDataSize-Bytes",
        "Streams-Requests",
        "ChangeDataCaptureUnits-Kinesis",
        "ChangeDataCaptureUnits-ElasticViews",
    }
)
# Every usage type R17 knows on a table: the ones it prices in both classes and the ones above.
# Any other on the table and it is left alone (review of #235: B1): an ``IA-`` type (already
# Standard-IA, or for part of the window), vector search and vector writes and bulk puts (25%
# more in Standard-IA, up to 27% for vector search: not priced here), data transfer, or a type
# AWS adds later.
DYNAMODB_KNOWN = frozenset({_DDB_STORAGE, *DYNAMODB_THROUGHPUT, *DYNAMODB_SAME_IN_BOTH})
# A table's lines and its indexes' (``.../table/<name>/index/<index>``) are the table's.
_TABLE_ARN = re.compile(r"^(?P<arn>arn:[^:]+:dynamodb:[^:]*:[^:]*:table/(?P<name>[^/]+))")


def _top_rate(lines: list[BilledUsage]) -> float:
    """The highest daily cost per unit: the full rate, past any free tier."""
    return max((line.cost / line.quantity for line in lines if line.quantity > 0), default=0.0)


def dynamodb_standard_ia(ctx: Context, resources: list[Resource]) -> Iterator[Candidate]:
    """R17_dynamodb_standard_ia.

    now   = the table's storage + reads and writes billed over 30 days
    after = storage GB-months x its highest daily storage rate x IA_STORAGE_RATIO
            + each read and write usage type's units x its highest daily rate
              x IA_THROUGHPUT_RATIO
    The highest daily rate is the full price past the free tier (25 GB-months, 25 WCU and
    25 RCU for Standard only), and Standard-IA has no free tier: free usage lowers the
    saving, never raises it. The loader reads every line billed to the table. Fails closed
    when: a usage type on the table is not in DYNAMODB_KNOWN (an ``IA-`` type: already
    Standard-IA; vector search, vector writes, bulk puts: they cost more in Standard-IA and
    are not priced here; anything else); reserved capacity anywhere in the account and Region
    (it applies to Standard tables only); no read or write line names the table (their cost
    is unknown); a usage type billed only at zero; storage not billed every day since the
    window's first day (the last unbroken run: a newer table has not shown a month of reads
    and writes; it also means at least HIGH_CONFIDENCE_DAYS days). Changing the table class
    has no charge of its own.
    """
    found = _window(ctx)
    if found is None:
        return
    ends, lines = found
    tables: dict[Key, list[tuple[str, BilledUsage]]] = defaultdict(list)
    arns: dict[Key, str] = {}
    reserved: set[tuple[str, str]] = set()
    for line in lines:
        if line.service_code != DYNAMODB:
            continue
        if line.covered_cost > 0:
            reserved.add((line.account_id, line.region_id))
        m = _TABLE_ARN.match(line.resource_id)
        if m is None:
            continue
        key = (line.account_id, line.region_id, m["name"])
        arns[key] = m["arn"]
        tables[key].append((bare_usage_type(line.usage_type), line))
    for key, items in sorted(tables.items()):
        end = ends[key[0]]
        if key[:2] in reserved or {kind for kind, _ in items} - DYNAMODB_KNOWN:
            continue  # reserved capacity, or a charge the rule cannot price in Standard-IA
        storage = [line for kind, line in items if kind == _DDB_STORAGE]
        by_kind: dict[str, list[BilledUsage]] = defaultdict(list)
        for kind, line in items:
            if kind in DYNAMODB_THROUGHPUT:
                by_kind[kind].append(line)
        if not storage or not by_kind:
            continue
        b = _billed(storage, key)
        if not _whole_window(b, end):
            continue  # newer than the window, or gaps: a month of use is not shown
        if not _still_billed(b, end):
            continue
        groups = [(IA_STORAGE_RATIO, storage)]
        groups += [(IA_THROUGHPUT_RATIO, group) for _, group in sorted(by_kind.items())]
        rates = [_top_rate(group) for _, group in groups]
        if min(rates) <= 0:
            continue  # billed only at zero (free tier or covered): no price to compare
        cost_after = sum(
            sum(line.quantity for line in group) * rate * ratio
            for (ratio, group), rate in zip(groups, rates, strict=True)
        )
        storage_usd = sum(line.cost for line in storage)
        throughput = [line for group in by_kind.values() for line in group]
        throughput_usd = sum(line.cost for line in throughput)
        cost_now = storage_usd + throughput_usd
        if cost_now - cost_after < MIN_SAVING_USD:
            continue
        r = _billed_resource(ctx, _billed(storage + throughput, key), "dynamodb_table", key[2],
                             arns[key])  # fmt: skip
        if ctx.settings.ignores(r.tags):
            continue
        notes = ["requests_cost_more_in_ia"]
        confidence = _confidence(len(b.days), notes)
        name = key[2]
        region = _region_args(r)
        yield Candidate(
            rule_id="R17_dynamodb_standard_ia",
            rule_version=1,
            type="dynamodb_table_class_ia",
            resource=r,
            title=f"Change table {name} to DynamoDB Standard-IA: storage is most of its cost",
            # The table's ARN as billed: the bill check reads that exact ID (review of #235,
            # round 2: S2).
            current_config={"tableClass": "STANDARD", "storageUsd": storage_usd,
                            "throughputUsd": throughput_usd, "tableArn": arns[key]},
            recommended_config={"tableClass": "STANDARD_INFREQUENT_ACCESS"},
            cost_now=cost_now,
            cost_after=cost_after,
            basis="effective_rate",
            effort="S",
            reversibility="reversible",
            confidence=confidence,
            confidence_notes=notes,
            risk_factors=[*env_factor(r.tags), {"factor": "table_class_change_limit", "points": 5}],
            evidence=[
                {"kind": "storageUsd", "value": storage_usd, "days": WINDOW_DAYS},
                {"kind": "throughputUsd", "value": throughput_usd, "days": WINDOW_DAYS},
                {"kind": "storedGbMonth", "value": round(sum(x.quantity for x in storage), 1),
                 "days": WINDOW_DAYS},
                *_evidence(_billed(storage + throughput, key), end),
            ],
            rule_config={"windowDays": WINDOW_DAYS, "minSavingUsd": MIN_SAVING_USD,
                         "iaStorageRatio": IA_STORAGE_RATIO,
                         "iaThroughputRatio": IA_THROUGHPUT_RATIO},
            console_steps=[
                "Open the table in the DynamoDB console.",
                "Choose Actions, then Update table class.",
                "Choose DynamoDB Standard-IA and save. The table stays available while the "
                "class changes in the background.",
            ],
            fix={
                "steps": [
                    _cli("aws", "dynamodb", "describe-table", "--table-name", name, "--query",
                         "Table.TableClassSummary", *region),
                    _cli("aws", "dynamodb", "update-table", "--table-name", name,
                         "--table-class", "STANDARD_INFREQUENT_ACCESS", *region),
                ],
                "rollback": [
                    _cli("aws", "dynamodb", "update-table", "--table-name", name,
                         "--table-class", "STANDARD", *region),
                ],
                "notes": "Standard-IA stores data for about 60% less and charges about 25% "
                "more for reads and writes; the saving already counts both. Speed, durability "
                "and availability stay the same and no code changes. A table's class can "
                "change at most twice in 30 days. Reserved capacity does not apply to "
                "Standard-IA tables. For a global table, check each replica's class too.",
            },
        )  # fmt: skip


# --- R19: idle Kinesis data streams ------------------------------------------------------------

KINESIS = "AmazonKinesis"
_STREAM_ARN = re.compile(r":stream/(?P<name>[^/]+)$")
_SHARD_HOURS = "Storage-ShardHour"
_EXTENDED_HOURS = "Extended-ShardHour"
_STREAM_HOURS = "OnDemand-StreamHour"
_PUTS = "PutRequestPayloadUnits"
_DATA_IN = "OnDemand-BilledIncomingBytes"
_WRITES = {_PUTS, _DATA_IN}
_LONG_TERM = {"LongTermRetention-ByteHrs", "OnDemand-LongTermRetention-ByteHrs"}
# On-demand Advantage: "an account-level setting ... for all On-demand streams in the Region";
# it bills no stream-hours ("you no longer see fixed, per-stream charges") and commits the
# account to 25 MiB/s in and out (KDS developer guide, read 31 Dec 2026). Its usage types,
# without the Region prefix: every Advantage one in AWS's AmazonKinesis Price List (offer
# 20261210175517, current on 31 Dec 2026: group "OnDemand Advantage", and the Advantage queue
# and channel lines). The shortfall under the commitment is billed as the first two
# (operations AdvantageDataIngestionShortfall and AdvantageDataRetrievalShortfall): a charge
# "at the account level" (pricing page), which may name no stream (no resource ID).
ADVANTAGE_USAGE_TYPES = frozenset({
    "Advantage-BilledIncomingBytes",
    "Advantage-BilledOutgoingBytes",
    "Advantage-RetentionByteHrs",
    "OnDemandAdvantage-QueueBytes",
    "On-demand-Advantage-Channel-ProcessedBytes-S3Destination",
    "On-demand-Advantage-Channel-ProcessedBytes-S3TablesDestination",
})  # fmt: skip


def on_demand_advantage(usage_type: str) -> bool:
    """A Kinesis line billed under On-demand Advantage (``EU-``, ``USE1-``... prefix or none):
    R19 and its bill check say nothing of a stream in that account and Region. The six
    listed types, or any type with "advantage" in its name (any case): AWS added three in
    2026 (3 in the Nov 2025 and Jul 2026 offers, 5 in Sep, 6 in Dec), and one not listed
    yet must not let the check verify a stream it cannot see. On today's Price List the
    fallback gives the same six; a misfire only keeps R19 quiet (review of #235, round 3:
    S-r3-1)."""
    bare = bare_usage_type(usage_type)
    return bare in ADVANTAGE_USAGE_TYPES or "advantage" in bare.lower()


def _stream(resource_id: str) -> str:
    m = _STREAM_ARN.search(resource_id)
    return m["name"] if m else resource_id


def idle_kinesis_streams(ctx: Context, resources: list[Resource]) -> Iterator[Candidate]:
    """R19_idle_kinesis_stream.

    Kinesis Data Streams pricing (read 25 Dec 2026): a provisioned stream pays each shard by
    the hour (``Storage-ShardHour``, plus ``Extended-ShardHour`` for retention up to 7 days)
    and PUT payload units (``PutRequestPayloadUnits``); an on-demand Standard stream pays a
    stream-hour (``OnDemand-StreamHour``) and each GB written
    (``OnDemand-BilledIncomingBytes``). With nothing written for 30 days the stream holds no
    data; deleting it saves the hourly charges: monthly = cost billed / hours billed x 730.
    Fails closed when: the stream is not billed every day since the window's first day (30
    days without a write are not shown yet); anything was written; the bill names no stream,
    in the stream's account and Region, for the writes of the stream's own mode (PUT payload
    units for a shard-hour stream, data in for a stream-hour stream; ingestion drops lines
    without a resource ID, so otherwise writes cannot be told from no writes: review of #235,
    B3); long-term retention is billed (old data is kept and may be read); any On-demand
    Advantage line in the account and Region (it bills an account minimum, not
    stream-hours).
    """
    found = _window(ctx)
    if found is None:
        return
    ends, lines = found
    hours: dict[Key, _Billed] = {}
    shard_hours: dict[Key, float] = defaultdict(float)
    on_demand: set[Key] = set()
    provisioned: set[Key] = set()
    written: dict[Key, float] = defaultdict(float)
    long_term: set[Key] = set()
    advantage: set[tuple[str, str]] = set()
    attributed: set[tuple[str, str, str]] = set()  # (account, Region, write usage type)
    arns: dict[Key, str] = {}
    for line in lines:
        if line.service_code != KINESIS:
            continue
        kind = bare_usage_type(line.usage_type)
        key = (line.account_id, line.region_id, _stream(line.resource_id))
        if on_demand_advantage(kind):
            advantage.add(key[:2])
        elif kind in _WRITES:
            written[key] += line.quantity
            attributed.add((key[0], key[1], kind))
        elif kind in _LONG_TERM:
            long_term.add(key)
        elif kind in (_SHARD_HOURS, _EXTENDED_HOURS, _STREAM_HOURS):
            hours.setdefault(key, _Billed(*key)).add(line)
            if line.resource_id.startswith("arn:"):
                arns[key] = line.resource_id
            if kind == _SHARD_HOURS:
                shard_hours[key] += line.quantity
            if kind == _STREAM_HOURS:
                on_demand.add(key)
            else:
                provisioned.add(key)
    for key, b in sorted(hours.items()):
        end = ends[key[0]]
        if written.get(key, 0.0) > 0 or key in long_term or key[:2] in advantage:
            continue
        own = {_DATA_IN} if key in on_demand else set()
        own |= {_PUTS} if key in provisioned else set()
        if any((key[0], key[1], kind) not in attributed for kind in own):
            continue  # its writes are never named here: no write cannot be told from unnamed
        if b.cost <= 0 or not _whole_window(b, end) or not _still_billed(b, end):
            continue  # newer than the window, or deleted already
        monthly = _hourly(b) * HOURS_PER_MONTH
        if monthly < MIN_SAVING_USD:
            continue
        r = _billed_resource(ctx, b, "kinesis_stream", key[2], arns.get(key))
        if ctx.settings.ignores(r.tags):
            continue
        notes: list[str] = []
        confidence = _confidence(len(b.days), notes)
        name = key[2]
        region = _region_args(r)
        mode = "ON_DEMAND" if key in on_demand else "PROVISIONED"
        shards = max(1, round(shard_hours[key] / (24 * len(b.days))))
        export = f"{name}.json"
        if mode == "ON_DEMAND":
            recreate = _cli("aws", "kinesis", "create-stream", "--stream-name", name,
                            "--stream-mode-details", "StreamMode=ON_DEMAND", *region)  # fmt: skip
            size: list[dict[str, Any]] = []
        else:
            recreate = _cli("aws", "kinesis", "create-stream", "--stream-name", name,
                            "--shard-count", str(shards), *region)  # fmt: skip
            size = [{"kind": "shards", "value": shards}]
        yield Candidate(
            rule_id="R19_idle_kinesis_stream",
            rule_version=1,
            type="delete_idle_kinesis_stream",
            resource=r,
            title=f"Delete unused Kinesis data stream {name} (nothing written in "
            f"{WINDOW_DAYS} days)",
            current_config={"streamMode": mode, "hourlyUsd": _hourly(b),
                            "dataWritten": 0},
            recommended_config={"action": "delete"},
            cost_now=monthly,
            cost_after=0.0,
            basis="effective_rate",
            effort="S",
            reversibility="reversible",
            confidence=confidence,
            confidence_notes=notes,
            risk_factors=[*env_factor(r.tags), {"factor": "rare_jobs_may_use_it", "points": 10}],
            evidence=[
                {"kind": "dataWritten", "value": 0, "days": WINDOW_DAYS},
                {"kind": "streamMode", "value": mode},
                *size,
                *_evidence(b, end),
            ],
            rule_config={"windowDays": WINDOW_DAYS, "stillBilledDays": STILL_BILLED_DAYS,
                         "minSavingUsd": MIN_SAVING_USD},
            console_steps=[
                "Open the stream in the Kinesis console and note its capacity mode, shards, "
                "retention period, encryption and any consumers or applications that read it.",
                "Check that nothing that runs less than once a month (a yearly report, a "
                "disaster-recovery test) writes to it.",
                "Choose Actions, then Delete, and confirm.",
            ],
            fix={
                "steps": [
                    _cli("aws", "kinesis", "describe-stream-summary", "--stream-name", name,
                         *region) + f" > {export}",
                    _cli("aws", "kinesis", "delete-stream", "--stream-name", name, *region),
                ],
                "rollback": [recreate],
                "notes": f"The first command saves the stream's settings to {export}; take the "
                "retention period and encryption from it to create the stream again. Nothing "
                f"was written for {WINDOW_DAYS} days and no long-term retention is billed, so "
                "the stream holds no data. Deleting fails while enhanced fan-out consumers are "
                "registered: list them with list-stream-consumers and deregister them first. "
                "Remove any Lambda trigger or Firehose source that points at it too.",
            },
        )  # fmt: skip


# --- R20: idle Client VPN endpoints -------------------------------------------------------------

_CVPN_HOURS = "ClientVPN-EndpointHours"
_CVPN_CONNECTIONS = "ClientVPN-ConnectionHours"


def idle_client_vpn(ctx: Context, resources: list[Resource]) -> Iterator[Candidate]:
    """R20_idle_client_vpn.

    Client VPN charges "for each endpoint association and each VPN connection on an hourly
    basis" (Client VPN Administrator Guide, read 25 Dec 2026): ``ClientVPN-EndpointHours``,
    one unit per subnet association and hour, and ``ClientVPN-ConnectionHours``. With no
    connection hour in 30 days, removing the subnet associations saves the association
    charge: monthly = cost billed / hours billed x 730. Fails closed when no
    ``ClientVPN-ConnectionHours`` line on the bill names an endpoint, and for an endpoint not
    billed since the window's first day (30 days without a connection are not shown yet).
    """
    found = _window(ctx)
    if found is None:
        return
    ends, lines = found
    hours: dict[Key, _Billed] = {}
    connections: dict[Key, float] = defaultdict(float)
    attributed = False
    for line in lines:
        kind = bare_usage_type(line.usage_type)
        key = (line.account_id, line.region_id, short_id(line.resource_id))
        if kind == _CVPN_HOURS:
            hours.setdefault(key, _Billed(*key)).add(line)
        elif kind == _CVPN_CONNECTIONS:
            connections[key] += line.quantity
            attributed = True
    if not attributed:
        return  # the bill never names an endpoint for its connections: idle cannot be told
    for key, b in sorted(hours.items()):
        end = ends[key[0]]
        if connections.get(key, 0.0) > 0 or b.cost <= 0:
            continue
        if not _whole_window(b, end) or not _still_billed(b, end):
            continue  # newer than the window, or removed already
        monthly = _hourly(b) * HOURS_PER_MONTH
        if monthly < MIN_SAVING_USD:
            continue
        endpoint = key[2]
        r = _billed_resource(ctx, b, "client_vpn_endpoint", endpoint, None)
        if ctx.settings.ignores(r.tags):
            continue
        notes = ["routes_removed_with_subnet"]
        confidence = _confidence(len(b.days), notes)
        associations = max(1, round(b.quantity / (24 * len(b.days))))
        region = _region_args(r)
        export = f"{endpoint}.json"
        yield Candidate(
            rule_id="R20_idle_client_vpn",
            rule_version=1,
            type="disassociate_idle_client_vpn",
            resource=r,
            title=f"Remove the subnets from unused Client VPN endpoint {endpoint} (no "
            f"connections in {WINDOW_DAYS} days)",
            current_config={"subnetAssociations": associations,
                            "hourlyUsd": _hourly(b), "connectionHours": 0},
            recommended_config={"subnetAssociations": 0},
            cost_now=monthly,
            cost_after=0.0,
            basis="effective_rate",
            effort="S",
            reversibility="reversible",
            confidence=confidence,
            confidence_notes=notes,
            risk_factors=[*env_factor(r.tags), {"factor": "emergency_access_stops", "points": 15}],
            evidence=[
                {"kind": "connectionHours", "value": 0, "days": WINDOW_DAYS},
                {"kind": "subnetAssociations", "value": associations},
                *_evidence(b, end),
            ],
            rule_config={"windowDays": WINDOW_DAYS, "stillBilledDays": STILL_BILLED_DAYS,
                         "minSavingUsd": MIN_SAVING_USD},
            console_steps=[
                "Open Client VPN endpoints in the VPC console and select the endpoint.",
                "Check with the people it was set up for that nobody needs remote access "
                "through it, including in an emergency.",
                "On the Target network associations tab, select each association and choose "
                "Disassociate.",
                "To give access back, choose Associate target network, pick the subnet again "
                "and add back any routes it had.",
            ],
            fix={
                "steps": [
                    _cli("aws", "ec2", "describe-client-vpn-target-networks",
                         "--client-vpn-endpoint-id", endpoint, *region) + f" > {export}",
                    _cli("aws", "ec2", "disassociate-client-vpn-target-network",
                         "--client-vpn-endpoint-id", endpoint, "--association-id",
                         "<association-id>", *region),
                ],
                "rollback": [
                    _cli("aws", "ec2", "associate-client-vpn-target-network",
                         "--client-vpn-endpoint-id", endpoint, "--subnet-id", "<subnet-id>",
                         *region),
                ],
                "notes": f"The first command saves the endpoint's subnet associations to "
                f"{export}; run the second command for each association ID in it. With no "
                "subnet associated the hourly charge stops, and the endpoint, its "
                "certificates, authorization rules and client configuration stay. Removing an "
                "association also removes the routes created for it: add them back after "
                "associating again. To remove the endpoint completely, delete it instead "
                "(delete-client-vpn-endpoint).",
            },
        )  # fmt: skip


# --- R22: unused On-Demand Capacity Reservations -----------------------------------------------

_RESERVED = {"Reservation", "DedicatedRes"}
_UNUSED = {"UnusedBox", "UnusedDed"}
# An hour used for under 3.6 seconds is lost in the bill's rounding: a reservation counts
# as unused only when its unused hours reach its reserved hours, less this, every day.
USED_HOURS_TOLERANCE = 0.001
# The capacity reservation statuses of an active reservation's reserved and unused hours, and
# the one type R22 reads (CUR 2.0 capacity reservation columns, read 25 Dec 2026): a
# Cancelling one is already cancelled and billed to the end of its commitment, and a
# Capacity Block cannot be cancelled ("Cancel a Capacity Reservation", same date).
_ACTIVE_STATUSES = frozenset({"Reserved", "Unused"})
_ODCR = "ODCR"


def _values(column: str | None) -> set[str | None]:
    """A capacity reservation column's values on a bill row (None: a line had none)."""
    return {None} if column is None else set(column.split(","))


def unused_capacity_reservations(ctx: Context, resources: list[Resource]) -> Iterator[Candidate]:
    """R22_unused_capacity_reservation.

    A Capacity Reservation is charged at the On-Demand rate whether instances run in it or
    not (EC2 User Guide, Capacity Reservation pricing and billing, read 25 Dec 2026). The
    bill names it (its ARN) on four usage types only: ``Reservation`` / ``DedicatedRes``
    (the reserved instance-hours, at zero) and ``UnusedBox`` / ``UnusedDed`` (the reserved
    hours nothing ran in, at the On-Demand rate). Unused for every reserved hour of every
    day: cancelling saves the unused charge, monthly = cost billed / hours billed x 730.
    The CUR 2.0 capacity reservation columns (INCLUDE_CAPACITY_RESERVATION_DATA) give each
    line's status and type. Fails closed when (review of #235: B2): any line has no status
    or type (an export without the data, or rows loaded before migration 0090); a status
    other than Reserved or Unused (Cancelling: a future-dated reservation already cancelled
    and billed until its commitment ends; Used: something ran in it); a type other than ODCR
    (a Capacity Block cannot be cancelled). The bill does not show a commitment: the fix
    checks it first and stops while one runs (cancelling then costs 50% of the remaining
    commitment), and cancelling cannot be undone. Also fails closed when: any hour was used;
    no reserved-hours line (unused cannot be proved);
    a Savings Plan or Regional RI discounted the unused hours (cancelling frees a
    commitment, which is not a saving the bill can prove; R8's baseline never includes
    ``UnusedBox``, so it never counts this saving); nothing billed (a Capacity Block is paid
    up front); not billed every day since the window's first day (not unused for 30 days
    yet, or bills missing).
    """
    found = _window(ctx)
    if found is None:
        return
    ends, lines = found
    reserved: dict[Key, dict[date, float]] = defaultdict(lambda: defaultdict(float))
    unused: dict[Key, list[BilledUsage]] = defaultdict(list)
    types: dict[Key, set[str]] = defaultdict(set)
    statuses: dict[Key, set[str | None]] = defaultdict(set)
    kinds: dict[Key, set[str | None]] = defaultdict(set)
    arns: dict[Key, str] = {}
    for line in lines:
        if line.service_code != "AmazonEC2":
            continue
        kind, _, instance_type = bare_usage_type(line.usage_type).partition(":")
        if kind not in _RESERVED and kind not in _UNUSED:
            continue
        key = (line.account_id, line.region_id, short_id(line.resource_id))
        if line.resource_id.startswith("arn:"):
            arns[key] = line.resource_id
        types[key].add(instance_type)
        statuses[key] |= _values(line.capacity_reservation_status)
        kinds[key] |= _values(line.capacity_reservation_type)
        if kind in _RESERVED:
            reserved[key][line.day] += line.quantity
        else:
            unused[key].append(line)
    for key, idle in sorted(unused.items()):
        end = ends[key[0]]
        held = reserved.get(key)
        if not held or any(line.covered_cost > 0 for line in idle):
            continue
        if not statuses[key] <= _ACTIVE_STATUSES or kinds[key] != {_ODCR}:
            continue  # cancelling, a Capacity Block, used, or not known
        idle_by_day: dict[date, float] = defaultdict(float)
        for line in idle:
            idle_by_day[line.day] += line.quantity
        if any(idle_by_day[day] + USED_HOURS_TOLERANCE < qty for day, qty in held.items()):
            continue  # something ran in it
        b = _billed(idle, key)
        if b.cost <= 0 or not _whole_window(b, end) or not _still_billed(b, end):
            continue  # newer than the window, or cancelled already
        monthly = _hourly(b) * HOURS_PER_MONTH
        if monthly < MIN_SAVING_USD:
            continue
        r = _billed_resource(ctx, b, "capacity_reservation", key[2], arns.get(key))
        if ctx.settings.ignores(r.tags):
            continue
        notes = ["end_date_not_on_bill"]
        confidence = _confidence(len(b.days), notes)
        cr = key[2]
        instance_type = sorted(types[key])[0]
        count = max(1, round(max(held.values()) / 24))
        region = _region_args(r)
        export = f"{cr}.json"
        yield Candidate(
            rule_id="R22_unused_capacity_reservation",
            rule_version=1,
            type="cancel_unused_capacity_reservation",
            resource=r,
            title=f"Cancel unused capacity reservation {cr} ({count} x {instance_type}, "
            f"nothing ran in it for {WINDOW_DAYS} days)",
            current_config={"instanceType": instance_type, "instanceCount": count,
                            "hourlyUsd": _hourly(b)},
            recommended_config={"action": "cancel"},
            cost_now=monthly,
            cost_after=0.0,
            basis="effective_rate",
            effort="S",
            reversibility="irreversible",
            confidence=confidence,
            confidence_notes=notes,
            risk_factors=[*env_factor(r.tags),
                          {"factor": "capacity_may_not_come_back", "points": 25}],
            evidence=[
                {"kind": "instanceType", "value": instance_type},
                {"kind": "reservedInstances", "value": count},
                {"kind": "usedHours", "value": 0, "days": WINDOW_DAYS},
                {"kind": "capacityCommitment", "value": "unknown"},
                *_evidence(b, end),
            ],
            rule_config={"windowDays": WINDOW_DAYS, "stillBilledDays": STILL_BILLED_DAYS,
                         "minSavingUsd": MIN_SAVING_USD},
            console_steps=[
                "Open Capacity Reservations in the EC2 console, select the reservation and "
                "note its instance type, platform, Availability Zone, tenancy and count.",
                "Check its commitment: if it shows a commitment end date that has not passed, "
                "stop. Cancelling during a commitment costs 50% of the remaining commitment "
                "and the reservation stays billed until the commitment ends.",
                "Check that no launch template, Auto Scaling group or failover plan counts on "
                "it, and when it is set to end.",
                "Choose Actions, then Cancel reservation, and confirm. This cannot be undone.",
            ],
            fix={
                "steps": [
                    _cli("aws", "ec2", "describe-capacity-reservations",
                         "--capacity-reservation-ids", cr, *region) + f" > {export}",
                    _cli("aws", "ec2", "describe-capacity-reservations",
                         "--capacity-reservation-ids", cr, "--query",
                         "CapacityReservations[0].[State,ReservationType,"
                         "CommitmentInfo.CommitmentEndDate]", *region),
                    _cli("aws", "ec2", "cancel-capacity-reservation",
                         "--capacity-reservation-id", cr, *region),
                ],
                "rollback": [
                    _cli("aws", "ec2", "create-capacity-reservation", "--instance-type",
                         instance_type, "--instance-count", str(count), "--instance-platform",
                         "<platform>", "--availability-zone", "<availability-zone>", *region),
                ],
                "notes": f"The first command saves the reservation's settings to {export}; take "
                "the platform, Availability Zone and tenancy from it to reserve again. Go on "
                "only if the second shows active, default and no commitment end date (None) "
                "or one that has passed: while a commitment runs, cancelling costs 50% of the "
                "remaining commitment and the reservation is billed until the commitment ends, "
                "and a Capacity Block (capacity-block) cannot be cancelled. Cancelling cannot "
                "be undone; reserving again makes a new reservation. The charge stops when the "
                "reservation is cancelled. AWS may not have the "
                "capacity if you need it again later. A reservation shared with other "
                "accounts, or part of a Capacity Reservation Fleet, is cancelled from the "
                "owner account or the fleet.",
            },
        )  # fmt: skip


# --- R16: Lambda provisioned concurrency that served no request ---------------------------------

LAMBDA = "AWSLambda"
# AWSLambda Price List usage types (groups AWS-Lambda-Provisioned-Concurrency[-ARM] and
# AWS-Lambda-Duration-Provisioned[-ARM]; tests/fixtures/pricing/price_list_eu_west_2_compute
# .json, version 20261210235912).
_PROVISIONED = {"Lambda-Provisioned-Concurrency", "Lambda-Provisioned-Concurrency-ARM"}
_PROVISIONED_DURATION = {"Lambda-Provisioned-GB-Second", "Lambda-Provisioned-GB-Second-ARM"}
# On-demand duration (group AWS-Lambda-Duration[-ARM]): read only to see that the bill names
# functions for their duration in an account and Region.
_DURATION = {"Lambda-GB-Second", "Lambda-GB-Second-ARM"}
# A function ARN, with or without its version or alias, or a bare function name (the CUR
# line-item page names "Lambda function name" as Lambda's resource identifier).
_FUNCTION_ARN = re.compile(
    r"^arn:[^:]+:lambda:[^:]+:[0-9]{12}:function:(?P<name>[A-Za-z0-9_-]+)"
    r"(:(?P<qualifier>[A-Za-z0-9_$-]+))?$"
)
_FUNCTION_NAME = re.compile(r"^[A-Za-z0-9_-]+$")


def lambda_function(resource_id: str) -> tuple[str, str | None] | None:
    """(function name, version or alias) of a Lambda bill line's resource ID, or None when it
    is neither a function ARN nor a function name."""
    m = _FUNCTION_ARN.match(resource_id)
    if m is not None:
        return m["name"], m["qualifier"]
    if _FUNCTION_NAME.match(resource_id):
        return resource_id, None
    return None


def idle_lambda_provisioned_concurrency(
    ctx: Context, resources: list[Resource]
) -> Iterator[Candidate]:
    """R16_lambda_provisioned_idle: provisioned concurrency that served no request in 30 days.

    Lambda bills provisioned concurrency (``Lambda-Provisioned-Concurrency[-ARM]``, GB-seconds)
    from the time it is enabled on a version or alias until it is disabled, and the requests
    it serves as provisioned duration (``Lambda-Provisioned-GB-Second[-ARM]``; Lambda pricing,
    read 25 Dec 2026). Billed every day since the window's first day and still billed, with
    no provisioned duration at all: nothing used it, and removing it saves its charge,
    monthly = provisioned-concurrency cost billed / hours billed x 730 (effective cost, so a
    Savings Plan's discount is already in it; R8 nets this saving, see
    ``commitments/service.py`` ``netted_savings``). Removing it has no charge of its own.
    Ingestion drops lines without a resource ID, so "no provisioned duration" is only
    believed where the bill names functions for their duration: the rule fails closed unless
    a provisioned or on-demand duration line names a function in the same account and Region
    (review of #235: B3).
    The key is the bill line's resource ID exactly as the bill gives it (a function name, its
    ARN, or the ARN of a version or alias). Provisioned duration billed under any ID of the
    same function (any version or alias, or none) counts as use for all of them, so a
    function whose bill does not say which alias served the requests is left alone (fail
    closed); two idle aliases billed apart get one recommendation each. Any provisioned
    duration is move M21's ground (right-size or schedule from metrics); M21 says nothing
    for a function whose bill shows provisioned concurrency and no provisioned duration
    (``costmap/deploy/tune.py`` ``_m21``), which is this rule's. If Lambda bills the
    initialization of an environment that never served a request as provisioned duration,
    such a function is left alone too (fail closed).
    """
    found = _window(ctx)
    if found is None:
        return
    ends, lines = found
    provisioned: dict[Key, list[BilledUsage]] = defaultdict(list)
    served: set[Key] = set()
    named: set[tuple[str, str]] = set()  # (account, Region): a duration line names a function
    for line in lines:
        if line.service_code != LAMBDA:
            continue
        kind = bare_usage_type(line.usage_type)
        if kind not in _PROVISIONED | _PROVISIONED_DURATION | _DURATION:
            continue
        function = lambda_function(line.resource_id)
        if function is None:
            continue  # not attributed to a function: nothing can be said
        if kind in _PROVISIONED:
            provisioned[(line.account_id, line.region_id, line.resource_id)].append(line)
            continue
        named.add((line.account_id, line.region_id))
        if kind in _PROVISIONED_DURATION and (line.quantity > 0 or line.cost > 0):
            served.add((line.account_id, line.region_id, function[0]))
    for key, pc in sorted(provisioned.items()):
        end = ends[key[0]]
        name, qualifier = lambda_function(key[2]) or (key[2], None)
        if (key[0], key[1], name) in served:
            continue  # it served requests: M21 right-sizes or schedules it
        if key[:2] not in named:
            continue  # the bill never names a function's duration here: unnamed is not unused
        b = _billed(pc, key)
        if b.quantity <= 0 or b.cost <= 0:
            continue
        if not _whole_window(b, end) or not _still_billed(b, end):
            continue  # newer than the window, or removed already
        saving = _hourly(b) * HOURS_PER_MONTH
        if saving < MIN_SAVING_USD:
            continue
        arn = key[2] if key[2].startswith("arn:") else None
        r = _billed_resource(ctx, b, "lambda_function", key[2], arn)
        if ctx.settings.ignores(r.tags):
            continue
        notes: list[str] = []
        if any(line.covered_cost > 0 for line in pc):
            notes.append("covered_by_savings_plan")
        confidence = _confidence(len(b.days), notes)
        region = _region_args(r)
        target = f"{name}:{qualifier}" if qualifier else name
        version = qualifier or "<qualifier>"
        export = f"{name}-provisioned-concurrency.json"
        yield Candidate(
            rule_id="R16_lambda_provisioned_idle",
            rule_version=1,
            type="remove_idle_provisioned_concurrency",
            resource=r,
            title=f"Remove provisioned concurrency from Lambda function {target}: it served no "
            f"request in {WINDOW_DAYS} days",
            current_config={"function": name, "qualifier": qualifier,
                            "provisionedGbSeconds": b.quantity},
            recommended_config={"provisionedConcurrency": 0},
            cost_now=saving,
            cost_after=0.0,
            basis="effective_rate",
            effort="S",
            reversibility="reversible",
            confidence=confidence,
            confidence_notes=notes,
            risk_factors=[*env_factor(r.tags), {"factor": "cold_starts_return", "points": 10}],
            evidence=[
                {"kind": "provisionedConcurrencyUsd", "value": b.cost, "days": WINDOW_DAYS},
                {"kind": "provisionedGbSeconds", "value": b.quantity, "days": WINDOW_DAYS},
                {"kind": "provisionedRequestGbSeconds", "value": 0, "days": WINDOW_DAYS},
                *_evidence(b, end),
            ],
            rule_config={"windowDays": WINDOW_DAYS, "stillBilledDays": STILL_BILLED_DAYS,
                         "minSavingUsd": MIN_SAVING_USD},
            console_steps=[
                "Open the function in the Lambda console, choose Configuration, then "
                "Concurrency, and note each provisioned concurrency setting.",
                "Check that nothing is about to start calling it (a launch, a seasonal job) "
                "and whether a scheduled scaling rule (Application Auto Scaling) manages it.",
                "Select the setting and choose Remove.",
            ],
            fix={
                "steps": [
                    _cli("aws", "lambda", "list-provisioned-concurrency-configs",
                         "--function-name", name, *region) + f" > {export}",
                    _cli("aws", "lambda", "delete-provisioned-concurrency-config",
                         "--function-name", name, "--qualifier", version, *region),
                ],
                "rollback": [
                    _cli("aws", "lambda", "put-provisioned-concurrency-config",
                         "--function-name", name, "--qualifier", version,
                         "--provisioned-concurrent-executions", "<count>", *region),
                ],
                "notes": f"The first command saves the function's provisioned concurrency "
                f"settings to {export}; the count to put back is its "
                "RequestedProvisionedConcurrentExecutions. "
                + ("" if qualifier else "The bill does not name the version or alias: run "
                   "the second command for each Qualifier in the file (the part of "
                   "FunctionArn after the function name). ")
                + "If Application Auto Scaling manages it, deregister the scalable target "
                "first, or it adds the concurrency back. Requests still run without it, with "
                "a cold start when a new execution environment starts.",
            },
        )  # fmt: skip


# The AWS rules of this module, in evaluation order (analysis/registry.py; ADR-018).
RULE_SPECS: tuple[RuleSpec, ...] = (
    RuleSpec(
        id="R3c",
        provider="aws",
        rule_ids=("R3c_ebs_io1_gp3",),
        resource_types=frozenset({"ebs_volume"}),
        version=1,
        evaluate=ebs_io1_to_gp3,
    ),
    RuleSpec(
        id="R17",
        provider="aws",
        rule_ids=("R17_dynamodb_standard_ia",),
        resource_types=frozenset({"dynamodb_table"}),
        version=1,
        evaluate=dynamodb_standard_ia,
    ),
    RuleSpec(
        id="R19",
        provider="aws",
        rule_ids=("R19_idle_kinesis_stream",),
        resource_types=frozenset({"kinesis_stream"}),
        version=1,
        evaluate=idle_kinesis_streams,
    ),
    RuleSpec(
        id="R20",
        provider="aws",
        rule_ids=("R20_idle_client_vpn",),
        resource_types=frozenset({"client_vpn_endpoint"}),
        version=1,
        evaluate=idle_client_vpn,
    ),
    RuleSpec(
        id="R22",
        provider="aws",
        rule_ids=("R22_unused_capacity_reservation",),
        resource_types=frozenset({"capacity_reservation"}),
        version=1,
        evaluate=unused_capacity_reservations,
    ),
    RuleSpec(
        id="R16",
        provider="aws",
        rule_ids=("R16_lambda_provisioned_idle",),
        resource_types=frozenset({"lambda_function"}),
        version=1,
        evaluate=idle_lambda_provisioned_concurrency,
    ),
)
