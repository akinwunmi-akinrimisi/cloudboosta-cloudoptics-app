"""Billing-only rules: R6b Extended Support charges, R10 idle NAT gateways and R15 idle VPC
interface endpoints (the S3 and RDS storage rules of ADR-031 are in ``analysis/storage.py``).

They read the per-resource CUR lines in ``cost_resource_daily`` rather than the inventory
(PRD FR-ANA-06b, FR-ANA-14, PRD v2 4c):

- R6b: an RDS (MySQL, PostgreSQL, Aurora) database or EKS cluster billed for Extended
  Support. Upgrading to a version in standard support removes the charge; the saving is
  that charge over the last 30 days of bills. Medium risk: an engine or Kubernetes upgrade
  needs testing.
- R10: a NAT gateway billed ``NatGateway-Hours`` and no ``NatGateway-Bytes`` over the last
  30 days. Deleting it saves the hourly charge. From template 2.0.4 the inventory records the
  route tables that send traffic to each gateway: routes still pointing at it raise the risk
  and the fix lists them (changing them is the customer's decision); none clears the
  "routes unchecked" factor. Without route data (an older template, or not scanned) the fix
  starts by finding the routes.
- R15: an interface VPC endpoint billed ``VpcEndpoint-Hours`` and no ``VpcEndpoint-Bytes``
  over the last 30 days (ADR-031). Deleting it saves the hourly charge (per endpoint and
  Availability Zone). Fails closed when no ``VpcEndpoint-Bytes`` line on the bill carries an
  endpoint's resource ID: then traffic cannot be told apart from no traffic.

The window is the 30 days up to the newest day on the account's own bill (CUR arrives a day
or two late, and one account's bill can be days behind another's), not up to today. Savings
are at the tenant's own rate (``effective_rate``).
"""

from __future__ import annotations

import re
import uuid
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal
from urllib.parse import quote

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.analysis.pricing import HOURS_PER_MONTH
from cloudoptics.analysis.registry import RuleSpec
from cloudoptics.analysis.rules import (
    BilledUsage,
    Candidate,
    Confidence,
    Context,
    Resource,
    _cli,
    _region_args,
    env_factor,
    parse_time,
)

WINDOW_DAYS = 30
# The Region code that starts most usage types ("EU-", "USE1-", "AFS1-"; none for some
# us-east-1 types): AWS Region billing codes, read 25 Dec 2026.
REGION_PREFIX = r"^(EU|[A-Z]{3}[0-9])-"
# Usage types these rules read, as a PostgreSQL ``~*`` pattern (EKS writes
# "extendedSupport"). R15 reads interface endpoints only (not GWLBE or resource endpoints);
# R3b reads RDS io1/io2 instance storage only (not Multi-AZ DB clusters or SQL Server
# mirroring, ``RDS:Mirror-*``); R20 reads Client VPN (AmazonVPC price list, 25 Dec 2026).
BILLED_USAGE_TYPES = (
    r"NatGateway-(Hours|Bytes)$|ExtendedSupport"
    r"|^((EU|[A-Z]{3}[0-9])-)?(VpcEndpoint-(Hours|Bytes)|ClientVPN-(EndpointHours|ConnectionHours)"
    r"|RDS:(Multi-AZ-)?(PIOPS|IO2-PIOPS|PIOPS-Storage|PIOPS-Storage-IO2))$"
)
# S3 lines the R14 rules read (only lines whose service is AmazonS3: CloudWatch Logs and
# EFS bill TimedStorage-ByteHrs too). The anchored pattern leaves out S3 Tables, Vectors,
# Files and Annotation storage ("Tables-TimedStorage-..." and the like).
S3_USAGE_TYPES = (
    r"^((EU|[A-Z]{3}[0-9])-)?(TimedStorage-(ByteHrs|(SIA|ZIA|GIR)-(ByteHrs|SmObjects)"
    r"|INT-(FA|IA|AIA|AA|DAA)-ByteHrs)|Retrieval-(SIA|ZIA|GIR)"
    r"|EarlyDelete-(SIA|ZIA|GIR)(-SmObjects)?|Monitoring-Automation-INT)$"
)
# The Intelligent-Tiering lines R14_s3_int_frequent reads over a longer history: AWS moves an
# object to Infrequent Access after 30 days without access, so the rule must see data that
# was already in the bucket 30 days (plus STILL_BILLED_DAYS) before the bill's last day.
S3_INT_USAGE_TYPES = (
    r"^((EU|[A-Z]{3}[0-9])-)?(TimedStorage-INT-(FA|IA|AIA|AA|DAA)-ByteHrs"
    r"|Monitoring-Automation-INT)$"
)
# EC2 lines the second set reads (ADR-031): R3c EBS io1 volumes (not io2, io2a or Multi-AZ
# volumes) and R22 the four usage types that carry a Capacity Reservation's ID ("UnusedBox,
# UnusedDed, Reservation, and DedicatedRes", EC2 User Guide, read 25 Dec 2026).
EC2_USAGE_TYPES = (
    r"^((EU|[A-Z]{3}[0-9])-)?(EBS:Volume(Usage|P-IOPS)\.piops"
    r"|(UnusedBox|UnusedDed|Reservation|DedicatedRes):[^:]+)$"
)
# R17: DynamoDB table storage and reads and writes, Standard and Standard-IA (``IA-``)
# (AmazonDynamoDB price list, 25 Dec 2026), and every other line billed to a table or its
# index (``DYNAMODB_TABLE``): R17 fails closed on a usage type it does not price and does not
# know to cost the same in both table classes (review of #235: B1).
DYNAMODB_USAGE_TYPES = (
    r"^((EU|[A-Z]{3}[0-9])-)?(IA-)?(TimedStorage-ByteHrs|(Read|Write|ReplWrite)RequestUnits"
    r"|(Read|Write|ReplWrite)CapacityUnit-Hrs)$"
)
DYNAMODB_TABLE = r"^arn:[^:]+:dynamodb:[^:]*:[^:]*:table/"
# R19: Kinesis Data Streams shard and stream hours, writes, long-term retention (AmazonKinesis
# price list, 25 Dec 2026) and every On-demand Advantage usage type
# (``services.ADVANTAGE_USAGE_TYPES``: offer 20261210175517, read 31 Dec 2026), and any other
# with "Advantage" in its name, a type AWS adds later (``~*``: any case; review of #235,
# round 3: S-r3-1).
KINESIS_USAGE_TYPES = (
    r"^((EU|[A-Z]{3}[0-9])-)?(Storage-ShardHour|Extended-ShardHour|PutRequestPayloadUnits"
    r"|OnDemand-(StreamHour|BilledIncomingBytes|LongTermRetention-ByteHrs)"
    r"|LongTermRetention-ByteHrs|Advantage-(BilledIncomingBytes|BilledOutgoingBytes"
    r"|RetentionByteHrs)|OnDemandAdvantage-QueueBytes"
    r"|On-demand-Advantage-Channel-ProcessedBytes-S3(Tables)?Destination"
    r"|[A-Za-z0-9-]*Advantage[A-Za-z0-9-]*)$"
)
# R16: Lambda provisioned concurrency, the requests it served and on-demand duration, x86 and
# Arm (AWSLambda price list usage types, groups AWS-Lambda-Provisioned-Concurrency[-ARM],
# AWS-Lambda-Duration-Provisioned[-ARM] and AWS-Lambda-Duration[-ARM]); not requests. A
# duration line shows the bill names functions for their duration in that account and Region
# (review of #235: B3).
LAMBDA_USAGE_TYPES = (
    r"^((EU|[A-Z]{3}[0-9])-)?Lambda-(Provisioned-(Concurrency|GB-Second)|GB-Second)(-ARM)?$"
)
# Each service's own usage types: a pattern read only for lines of that service
# (``load_billing`` names the same five services).
SERVICE_USAGE_TYPES = {
    "AmazonS3": S3_USAGE_TYPES,
    "AmazonEC2": EC2_USAGE_TYPES,
    "AmazonDynamoDB": DYNAMODB_USAGE_TYPES,
    "AmazonKinesis": KINESIS_USAGE_TYPES,
    "AWSLambda": LAMBDA_USAGE_TYPES,
}
_REGION_PREFIX = re.compile(REGION_PREFIX)
# A charge that stopped this many days before the bill's last day is gone (upgraded or
# deleted): no recommendation.
STILL_BILLED_DAYS = 2
# Days of Intelligent-Tiering lines loaded: two windows and the still-billed margin.
HISTORY_DAYS = 2 * WINDOW_DAYS + STILL_BILLED_DAYS
HIGH_CONFIDENCE_DAYS = 28
MEDIUM_CONFIDENCE_DAYS = 14
_NAMESPACE = uuid.UUID("6f1c3c2e-8f0a-4b7e-9d55-0c0c0c0c0c10")

# "AFS1-ExtendedSupport:Yr1-Yr2:PostgreSQL11", "USE1-Aurora:ExtendedSupport:Yr1-Yr2:MySQL5.7"
_RDS_USAGE = re.compile(
    r"ExtendedSupport:(?P<years>[^:]+):(?P<engine>[A-Za-z]+)(?P<version>[\d.]+)"
)
# Usage-type engine -> (RDS CLI engine, Aurora CLI engine, display name)
_RDS_ENGINES = {
    "postgresql": ("postgres", "aurora-postgresql", "PostgreSQL"),
    "mysql": ("mysql", "aurora-mysql", "MySQL"),
}


# Each account's newest bill day: the newest day of any of its lines, whatever the service,
# over its connections that are not disconnected (as LOAD_BILLING). The rules' windows and
# the days the verification reads both count from it (review of #224, round 3: B2). Read
# from cost_resource_daily_newest_day_idx (0093): the recursive part walks the distinct
# account and connection pairs, each the first row after the last pair, and each pair's
# newest day is the end of its range, so the query reads a few index rows a pair, not every
# bill line (review of #224, round 4: S-r4-2). The tenant comes from row-level security.
NEWEST_BILL_DAYS = text(
    "WITH RECURSIVE pair AS ("
    "(SELECT provider_account_id AS account, connection_id FROM cost_resource_daily "
    "WHERE provider = :p ORDER BY provider_account_id, connection_id LIMIT 1) "
    "UNION ALL "
    "SELECT n.account, n.connection_id FROM pair CROSS JOIN LATERAL ("
    "SELECT provider_account_id AS account, connection_id FROM cost_resource_daily "
    "WHERE provider = :p "
    "AND (provider_account_id, connection_id) > (pair.account, pair.connection_id) "
    "ORDER BY provider_account_id, connection_id LIMIT 1) AS n) "
    "SELECT pair.account, max(last.day) FROM pair "
    "JOIN cloud_connection k ON k.id = pair.connection_id AND k.status <> 'disconnected' "
    "CROSS JOIN LATERAL (SELECT max(usage_date) AS day FROM cost_resource_daily "
    "WHERE provider = :p AND provider_account_id = pair.account "
    "AND connection_id = pair.connection_id) AS last "
    "GROUP BY pair.account"
)
# The lines the rules read: each account's last WINDOW_DAYS up to its own newest day
# (HISTORY_DAYS for S3 Intelligent-Tiering), from connections that are not disconnected.
LOAD_BILLING = text(
    "SELECT c.usage_date, c.provider_account_id, c.region_id, c.service_code, c.usage_type, "
    "c.resource_id, c.effective_cost_usd, c.usage_quantity, t.tags, "
    "coalesce(c.sp_effective_usd, 0) + coalesce(c.ri_effective_usd, 0) AS covered, "
    "c.capacity_reservation_status, c.capacity_reservation_type "
    "FROM cost_resource_daily c "
    "JOIN unnest(CAST(:accounts AS text[]), CAST(:ends AS date[])) AS last(account, d) "
    "ON last.account = btrim(c.provider_account_id) "
    "JOIN cloud_connection k ON k.id = c.connection_id "
    "LEFT JOIN tag_set t ON t.hash = c.tag_set_hash "
    "WHERE c.provider = 'aws' AND k.status <> 'disconnected' "
    "AND ((c.usage_date > last.d - :days AND (c.usage_type ~* :usage_types "
    "OR (c.service_code = 'AmazonS3' AND c.usage_type ~* :s3_usage_types) "
    "OR (c.service_code = 'AmazonEC2' AND c.usage_type ~* :ec2) "
    "OR (c.service_code = 'AmazonDynamoDB' "
    "AND (c.usage_type ~* :dynamodb OR c.resource_id ~ :dynamodb_table)) "
    "OR (c.service_code = 'AmazonKinesis' AND c.usage_type ~* :kinesis) "
    "OR (c.service_code = 'AWSLambda' AND c.usage_type ~* :lambda_usage_types))) "
    "OR (c.usage_date > last.d - :history_days AND c.service_code = 'AmazonS3' "
    "AND c.usage_type ~* :s3_int_usage_types)) "
    "ORDER BY c.usage_date, c.provider_account_id, c.region_id, c.resource_id, "
    "c.usage_type"
)


async def newest_bill_days(session: AsyncSession, provider: str = "aws") -> dict[str, date]:
    """Each account's newest bill day in ``cost_resource_daily``, over all of its lines (any
    service, any connection that is not disconnected), inside a tenant-scoped transaction.
    A resource's charges are read against its own account's newest day: accounts can be days
    apart (another connection, exports that arrive sooner), and a newer day of another
    account says nothing about this one. The engine calls it once per analysis, for the rules
    and the verification that follows; the daily verification job calls it itself."""
    rows = await session.execute(NEWEST_BILL_DAYS, {"p": provider})
    return {str(account).strip(): day for account, day in rows}


async def load_billing(
    session: AsyncSession, ends: dict[str, date] | None = None
) -> list[BilledUsage]:
    """Each account's last 30 days of per-resource lines up to its own newest bill day
    (``ends``, from ``newest_bill_days``; HISTORY_DAYS for S3 Intelligent-Tiering), inside a
    tenant-scoped transaction, in a fixed order.

    Lines from disconnected connections are left out: their recommendations expired.
    """
    if ends is None:
        ends = await newest_bill_days(session)
    accounts = sorted(ends)
    rows = await session.execute(
        LOAD_BILLING,
        {
            "accounts": accounts,
            "ends": [ends[account] for account in accounts],
            "days": WINDOW_DAYS,
            "history_days": HISTORY_DAYS,
            "usage_types": BILLED_USAGE_TYPES,
            "s3_usage_types": S3_USAGE_TYPES,
            "s3_int_usage_types": S3_INT_USAGE_TYPES,
            "ec2": EC2_USAGE_TYPES,
            "dynamodb": DYNAMODB_USAGE_TYPES,
            "dynamodb_table": DYNAMODB_TABLE,
            "kinesis": KINESIS_USAGE_TYPES,
            "lambda_usage_types": LAMBDA_USAGE_TYPES,
        },
    )
    return [
        BilledUsage(
            day=r.usage_date,
            account_id=r.provider_account_id.strip(),
            region_id=r.region_id or "global",
            service_code=r.service_code,
            usage_type=r.usage_type,
            resource_id=r.resource_id,
            cost=float(r.effective_cost_usd),
            quantity=float(r.usage_quantity),
            tags=bill_tags(r.tags),
            covered_cost=float(r.covered),
            capacity_reservation_status=r.capacity_reservation_status,
            capacity_reservation_type=r.capacity_reservation_type,
        )
        for r in rows
    ]


def bare_usage_type(usage_type: str) -> str:
    """``EU-TimedStorage-SIA-ByteHrs`` -> ``TimedStorage-SIA-ByteHrs``."""
    return _REGION_PREFIX.sub("", usage_type, count=1)


def bill_tags(tags: dict[str, str] | None) -> dict[str, str]:
    """CUR 2.0 prefixes user tags with ``user_``; the rules read them without it."""
    return {k.removeprefix("user_"): v for k, v in (tags or {}).items()}


@dataclass
class _Billed:
    account_id: str
    region_id: str
    resource_id: str
    usage_types: set[str] = field(default_factory=set)
    tags: dict[str, str] = field(default_factory=dict)
    cost: float = 0.0
    quantity: float = 0.0
    days: set[date] = field(default_factory=set)

    def add(self, line: BilledUsage) -> None:
        self.usage_types.add(line.usage_type)
        self.tags = self.tags or line.tags
        self.cost += line.cost
        self.quantity += line.quantity
        if line.cost > 0 or line.quantity > 0:
            self.days.add(line.day)


def newest_days(ctx: Context) -> dict[str, date]:
    """Each account's newest bill day: ``ctx.bill_ends`` (over all of its lines, from
    ``newest_bill_days``), or the newest of its lines here when that is newer (a bill loaded
    between the two reads, or lines given without ``bill_ends``). One account's newest day
    never moves another's window (review of #224, round 3: B2)."""
    ends = dict(ctx.bill_ends)
    for line in ctx.billing:
        if line.account_id not in ends or line.day > ends[line.account_id]:
            ends[line.account_id] = line.day
    return ends


def _window(ctx: Context) -> tuple[dict[str, date], list[BilledUsage]] | None:
    """Each account's newest bill day, and each account's lines of the 30 days up to it."""
    if not ctx.billing:
        return None
    ends = newest_days(ctx)
    return ends, [
        line
        for line in ctx.billing
        if line.day >= ends[line.account_id] - timedelta(days=WINDOW_DAYS - 1)
    ]


def complete_day(end: date) -> date:
    """The newest COMPLETE bill day of an account whose newest bill day is ``end``: the day
    before. CUR refreshes during the day, so the newest day is still filling (as
    ``costmap/costs.py`` ``cost_period`` says), and a quantity read from it can be a fraction
    of the real one. Every "now" quantity a rule shows or acts on (GB, objects, IOPS, a
    rollback value) comes from this day (review of #224, round 2: B1), and the verification
    reads it and the day before it."""
    return end - timedelta(days=1)


def _whole_window(b: _Billed, end: date) -> bool:
    """Billed every day since the first day of the window: "no use in 30 days" needs all 30
    days. The last unbroken run of billed days must start on the window's first day, so a
    resource billed on day 1 and again from day 21 (deleted and made again under the same ID,
    or bills missing) is not taken as 30 days old (review of #224, round 2: N6)."""
    if not b.days:
        return False
    first = max(b.days)
    while first - timedelta(days=1) in b.days:
        first -= timedelta(days=1)
    return first <= end - timedelta(days=WINDOW_DAYS - 1)


def _confidence(days: int, notes: list[str]) -> Confidence:
    if days >= HIGH_CONFIDENCE_DAYS:
        return "high"
    notes.append("short_billing_history")
    return "medium" if days >= MEDIUM_CONFIDENCE_DAYS else "low"


def short_id(resource_id: str) -> str:
    """``arn:aws:ec2:...:natgateway/nat-1`` -> ``nat-1``; ``...:db:ledger`` -> ``ledger``."""
    if not resource_id.startswith("arn:"):
        return resource_id
    return re.split(r"[:/]", resource_id)[-1]


def _billed_resource(
    ctx: Context, b: _Billed, resource_type: str, resource_id: str, arn: str | None
) -> Resource:
    """The inventory resource when it was scanned, otherwise one known only from the bill."""
    for key in (resource_id, arn):
        found = ctx.inventory.get((b.account_id, b.region_id, resource_type, key or ""))
        if found is not None:
            return found
    first = datetime.combine(min(b.days), time(), tzinfo=UTC)
    return Resource(
        id=uuid.uuid5(_NAMESPACE, f"{b.account_id}:{b.region_id}:{resource_type}:{resource_id}"),
        account_id=b.account_id,
        region_id=b.region_id,
        resource_type=resource_type,
        resource_id=resource_id,
        name=None,
        state=None,
        config={},
        tags=b.tags,
        state_since=first,
        first_seen_at=first,
        arn=arn,
        in_inventory=False,
    )


def _evidence(b: _Billed, end: date) -> list[dict[str, Any]]:
    return [
        {"kind": "billedDays", "value": len(b.days), "days": WINDOW_DAYS},
        {"kind": "billedThrough", "value": end.isoformat()},
        {"kind": "usageType", "value": ", ".join(sorted(b.usage_types))},
    ]


# --- R6b: Extended Support charges (FR-ANA-06b) -------------------------------------------


@dataclass(frozen=True)
class _Support:
    service: Literal["rds", "eks"]
    cluster: bool  # an Aurora or other RDS cluster rather than one DB instance
    engine: str | None  # the RDS CLI engine name, e.g. "postgres" or "aurora-mysql"
    engine_name: str | None  # "PostgreSQL" or "MySQL"
    version: str | None  # from the usage type, e.g. "11" or "5.7"
    years: str | None  # e.g. "Yr1-Yr2" (the charge goes up from year 3)


def _support(b: _Billed, service_code: str) -> _Support | None:
    if service_code == "AmazonEKS":
        return _Support("eks", True, None, None, None, None)
    if service_code != "AmazonRDS":
        return None
    cluster = ":cluster:" in b.resource_id
    for usage_type in sorted(b.usage_types):
        m = _RDS_USAGE.search(usage_type)
        if m is None:
            continue
        engines = _RDS_ENGINES.get(m["engine"].lower())
        if engines is None:
            return None  # only MySQL and PostgreSQL have Extended Support (PRD FR-ANA-06b)
        aurora = "aurora" in usage_type.lower() or cluster
        engine = engines[1] if aurora else engines[0]
        return _Support("rds", cluster, engine, engines[2], m["version"], m["years"])
    return _Support("rds", cluster, None, None, None, None)


def _rds_fix(r: Resource, s: _Support) -> tuple[dict[str, Any], list[str]]:
    region = _region_args(r)
    db = r.resource_id
    snap = f"{db}-before-upgrade"[:63]
    engine = s.engine or "<engine>"
    current = str(r.config.get("engineVersion") or s.version or "<current-version>")
    targets = _cli(
        "aws", "rds", "describe-db-engine-versions", "--engine", engine, "--engine-version",
        current, "--query", "DBEngineVersions[].ValidUpgradeTarget[].EngineVersion", *region,
    )  # fmt: skip
    if s.cluster:
        steps = [
            targets,
            _cli("aws", "rds", "create-db-cluster-snapshot", "--db-cluster-identifier", db,
                 "--db-cluster-snapshot-identifier", snap, *region),
            _cli("aws", "rds", "wait", "db-cluster-snapshot-available",
                 "--db-cluster-snapshot-identifier", snap, *region),
            _cli("aws", "rds", "modify-db-cluster", "--db-cluster-identifier", db,
                 "--engine-version", "<target-version>", "--allow-major-version-upgrade",
                 "--apply-immediately", *region),
        ]  # fmt: skip
        rollback = [
            _cli("aws", "rds", "restore-db-cluster-from-snapshot", "--db-cluster-identifier",
                 f"{db}-restored"[:63], "--snapshot-identifier", snap, "--engine", engine,
                 *region),
        ]  # fmt: skip
    else:
        steps = [
            targets,
            _cli("aws", "rds", "create-db-snapshot", "--db-instance-identifier", db,
                 "--db-snapshot-identifier", snap, *region),
            _cli("aws", "rds", "wait", "db-snapshot-available", "--db-snapshot-identifier",
                 snap, *region),
            _cli("aws", "rds", "modify-db-instance", "--db-instance-identifier", db,
                 "--engine-version", "<target-version>", "--allow-major-version-upgrade",
                 "--apply-immediately", *region),
        ]  # fmt: skip
        rollback = [
            _cli("aws", "rds", "restore-db-instance-from-db-snapshot",
                 "--db-instance-identifier", f"{db}-restored"[:63], "--db-snapshot-identifier",
                 snap, *region),
        ]  # fmt: skip
    console = [
        "Open the database in the AWS console.",
        "Test the upgrade first: restore a recent snapshot to a new database, upgrade that "
        "copy and run your application's tests against it.",
        "Choose Actions, then Take snapshot, and wait until the snapshot shows Available.",
        "Choose Modify, set the engine version to one in standard support, choose Continue, "
        "then pick when to apply it and choose Modify.",
    ]
    fix = {
        "steps": steps,
        "rollback": rollback,
        "notes": "Pick a target from the first command's list that is in standard support. "
        "Major upgrades take the database offline for a few minutes and cannot be undone in "
        "place: to go back, restore the snapshot to a new database and point the application "
        "at it. Upgrade any read replicas and check the parameter group for the new version.",
    }
    return fix, console


def _eks_fix(r: Resource) -> tuple[dict[str, Any], list[str]]:
    region = _region_args(r)
    name = r.resource_id
    steps = [
        _cli("aws", "eks", "describe-cluster", "--name", name, "--query", "cluster.version",
             *region),
        _cli("aws", "eks", "list-insights", "--cluster-name", name, *region),
        _cli("aws", "eks", "update-cluster-version", "--name", name, "--kubernetes-version",
             "<next-version>", *region),
        _cli("aws", "eks", "wait", "cluster-active", "--name", name, *region),
        _cli("aws", "eks", "update-nodegroup-version", "--cluster-name", name,
             "--nodegroup-name", "<nodegroup>", *region),
    ]  # fmt: skip
    console = [
        "Open the cluster in the AWS console.",
        "On the Upgrade insights tab, fix every check that is not passing.",
        "Back up the cluster's workloads (for example with Velero) before you start.",
        "Choose Upgrade now, pick the next Kubernetes version and choose Update.",
        "When the cluster is Active again, update each node group and add-on to match. "
        "Repeat one version at a time until the cluster is in standard support.",
    ]
    fix = {
        "steps": steps,
        "rollback": [],
        "notes": "EKS upgrades one minor version at a time and a control plane cannot be "
        "downgraded. To go back, create a cluster on the old version and restore the "
        "workloads from the backup.",
    }
    return fix, console


def extended_support(ctx: Context, resources: list[Resource]) -> Iterator[Candidate]:
    found = _window(ctx)
    if found is None:
        return
    ends, lines = found
    billed: dict[tuple[str, str, str, str], _Billed] = {}
    for line in lines:
        if "extendedsupport" not in line.usage_type.lower():
            continue
        key = (line.account_id, line.region_id, line.service_code, line.resource_id)
        billed.setdefault(key, _Billed(*key[:2], line.resource_id)).add(line)
    for (_, _, service_code, _), b in sorted(billed.items()):
        end = ends[b.account_id]
        if b.cost <= 0.01 or not b.days or max(b.days) < end - timedelta(STILL_BILLED_DAYS):
            continue
        support = _support(b, service_code)
        if support is None:
            continue
        arn = b.resource_id if b.resource_id.startswith("arn:") else None
        if support.service == "eks":
            resource_type, label = "eks_cluster", "EKS cluster"
        else:
            resource_type = "rds_cluster" if support.cluster else "rds_instance"
            label = "database cluster" if support.cluster else "database"
        r = _billed_resource(ctx, b, resource_type, short_id(b.resource_id), arn)
        if ctx.settings.ignores(r.tags):
            continue
        notes: list[str] = []
        confidence = _confidence(len(b.days), notes)
        version = str(r.config.get("engineVersion") or support.version or "")
        if support.service == "eks":
            fix, console = _eks_fix(r)
            what = "Kubernetes"
            target = {"action": "upgrade", "kubernetesVersion": "standard_support"}
            factors = [{"factor": "version_upgrade", "points": 35},
                       {"factor": "no_downgrade", "points": 10}]  # fmt: skip
            reversibility: Literal["with_snapshot", "irreversible"] = "irreversible"
        else:
            fix, console = _rds_fix(r, support)
            what = support.engine_name or "engine"
            target = {"action": "upgrade", "engineVersion": "standard_support"}
            factors = [{"factor": "version_upgrade", "points": 35}]
            reversibility = "with_snapshot"
        title_version = f" {version}" if version else ""
        yield Candidate(
            rule_id="R6b_extended_support",
            type="upgrade_extended_support",
            resource=r,
            title=f"Upgrade {label} {r.resource_id} off {what}{title_version} Extended Support",
            current_config={
                "service": support.service,
                "engine": support.engine,
                "version": version or None,
                "supportYears": support.years,
            },
            recommended_config=target,
            cost_now=b.cost,
            cost_after=0.0,
            basis="effective_rate",
            effort="M",
            reversibility=reversibility,
            confidence=confidence,
            confidence_notes=notes,
            risk_factors=[*env_factor(r.tags), *factors],
            evidence=[
                {"kind": "extendedSupportUsd", "value": round(b.cost, 2), "days": WINDOW_DAYS},
                *_evidence(b, end),
            ],
            rule_config={"windowDays": WINDOW_DAYS, "stillBilledDays": STILL_BILLED_DAYS},
            restart_required=True,
            console_steps=console,
            fix=fix,
        )


# --- R10: idle NAT gateways (FR-ANA-14) ---------------------------------------------------


# Route data older than this (scans stopped) is not trusted to say that no route points at it.
ROUTES_FRESH_DAYS = 7


@dataclass(frozen=True)
class _Routes:
    """What the inventory knows about the routes to one NAT gateway."""

    # checked: ``tables`` is the full list (maybe empty); access_needed: the role cannot read
    # route tables (a template before 2.0.4); unchecked: not scanned, stale or the call failed.
    status: Literal["checked", "access_needed", "unchecked"]
    tables: list[dict[str, Any]] = field(default_factory=list)


def _routes(ctx: Context, r: Resource) -> _Routes:
    if not r.in_inventory:
        return _Routes("unchecked")
    status = r.config.get("routeTablesStatus")
    if status == "access_denied":
        return _Routes("access_needed")
    tables = r.config.get("routeTables")
    checked = parse_time(r.config.get("routeTablesCheckedAt"))
    if status != "checked" or not isinstance(tables, list) or checked is None:
        return _Routes("unchecked")
    if tables:
        return _Routes("checked", tables)  # routes found are worth showing even if older
    if ctx.now - checked > timedelta(days=ROUTES_FRESH_DAYS):
        return _Routes("unchecked")
    return _Routes("checked")


def route_table_url(region: str, route_table_id: str) -> str:
    """The route table's page in the AWS console."""
    q = quote(region, safe="")
    return (
        f"https://{q}.console.aws.amazon.com/vpc/home?region={q}"
        f"#RouteTableDetails:RouteTableId={quote(route_table_id, safe='')}"
    )


def _destination_args(destination: str) -> list[str]:
    if destination.startswith("pl-"):
        return ["--destination-prefix-list-id", destination]
    if ":" in destination:
        return ["--destination-ipv6-cidr-block", destination]
    return ["--destination-cidr-block", destination]


def _route_fix(r: Resource, gateway: str, tables: list[dict[str, Any]]) -> dict[str, Any]:
    """The routes that still send traffic to the gateway: where to look and how to move each
    one. Changing a route is the customer's decision; Cloudoptics only advises it."""
    region = _region_args(r)
    out = []
    for t in tables:
        table_id = str(t.get("routeTableId"))
        destinations = [str(d) for d in t.get("destinations") or []]
        out.append(
            {
                "routeTableId": table_id,
                "vpcId": t.get("vpcId"),
                "destinations": destinations,
                "subnetIds": [str(s) for s in t.get("subnetIds") or []],
                "main": bool(t.get("main")),
                "consoleUrl": route_table_url(r.region_id, table_id),
                "inspect": _cli("aws", "ec2", "describe-route-tables", "--route-table-ids",
                                table_id, *region),
                "replace": [
                    _cli("aws", "ec2", "replace-route", "--route-table-id", table_id,
                         *_destination_args(d), "--nat-gateway-id", "<other-nat-gateway-id>",
                         *region)
                    for d in destinations
                ],
                "delete": [
                    _cli("aws", "ec2", "delete-route", "--route-table-id", table_id,
                         *_destination_args(d), *region)
                    for d in destinations
                ],
            }
        )  # fmt: skip
    return {"natGatewayId": gateway, "tables": out}


def _describe_table(t: dict[str, Any]) -> str:
    destinations = ", ".join(str(d) for d in t.get("destinations") or [])
    subnets = [str(s) for s in t.get("subnetIds") or []]
    if subnets:
        used_by = f"subnets {', '.join(subnets)}"
    elif t.get("main"):
        used_by = "every subnet without its own route table"
    else:
        used_by = "no subnet"
    main = ", main route table" if t.get("main") else ""
    return f"{t.get('routeTableId')} (VPC {t.get('vpcId')}{main}): {destinations}, for {used_by}"


def idle_nat_gateways(ctx: Context, resources: list[Resource]) -> Iterator[Candidate]:
    found = _window(ctx)
    if found is None:
        return
    ends, lines = found
    hours: dict[tuple[str, str, str], _Billed] = {}
    traffic: dict[tuple[str, str, str], float] = defaultdict(float)
    for line in lines:
        key = (line.account_id, line.region_id, short_id(line.resource_id))
        if line.usage_type.endswith("NatGateway-Hours"):
            hours.setdefault(key, _Billed(*key)).add(line)
        elif line.usage_type.endswith("NatGateway-Bytes"):
            traffic[key] += line.quantity
    for key, b in sorted(hours.items()):
        end = ends[key[0]]
        if traffic.get(key, 0.0) > 0 or b.quantity <= 0 or b.cost <= 0 or not b.days:
            continue
        if max(b.days) < end - timedelta(STILL_BILLED_DAYS):
            continue  # deleted already
        if not _whole_window(b, end):
            continue  # newer than the window: no traffic in 30 days is not shown
        gateway = key[2]
        r = _billed_resource(ctx, b, "nat_gateway", gateway, None)
        if ctx.settings.ignores(r.tags):
            continue
        routes = _routes(ctx, r)
        if routes.status == "checked" and routes.tables:
            notes = ["routes_still_point_here"]
            route_factor = [{"factor": "routes_point_here", "points": 30}]
        elif routes.status == "checked":
            notes = ["no_routes_to_it"]
            route_factor = []
        else:
            notes = [
                "route_tables_need_access_update"
                if routes.status == "access_needed"
                else "route_tables_not_checked"
            ]
            # The inventory has no route tables for it: a route may still point at it.
            route_factor = [{"factor": "routes_unchecked", "points": 15}]
        confidence = _confidence(len(b.days), notes)
        hourly = b.cost / b.quantity
        region = _region_args(r)
        export = f"{gateway}.json"
        save = _cli("aws", "ec2", "describe-nat-gateways", "--nat-gateway-ids", gateway,
                    *region) + f" > {export}"  # fmt: skip
        find_routes = _cli(
            "aws", "ec2", "describe-route-tables", "--filters",
            f"Name=route.nat-gateway-id,Values={gateway}", "--query",
            f"RouteTables[].[RouteTableId,Routes[?NatGatewayId==`{gateway}`].DestinationCidrBlock]",
            *region,
        )  # fmt: skip
        delete = _cli("aws", "ec2", "delete-nat-gateway", "--nat-gateway-id", gateway, *region)
        recreate = _cli("aws", "ec2", "create-nat-gateway", "--subnet-id", "<subnet-id>",
                        "--allocation-id", "<allocation-id>", *region)  # fmt: skip
        evidence: list[dict[str, Any]] = [
            {"kind": "natBytes", "value": 0, "days": WINDOW_DAYS},
            {"kind": "natHours", "value": round(b.quantity, 1), "days": WINDOW_DAYS},
            *_evidence(b, end),
        ]
        first_step = (
            "Open the NAT gateway in the AWS console and note its subnet, Elastic IP "
            "allocation ID and tags."
        )
        wait_step = "Wait a few days and check that nothing broke (no failed outbound calls)."
        last_step = (
            "Back on the NAT gateway, choose Actions, then Delete NAT gateway, and confirm. "
            "Keep its Elastic IP, or release it if you will not recreate the gateway."
        )
        fix_notes = (
            f"The first command saves the gateway's configuration to {export}; take the subnet "
            "and Elastic IP allocation from it to recreate the gateway."
        )
        extra: dict[str, Any] = {}
        if routes.status == "checked" and routes.tables:
            route_fix = _route_fix(r, gateway, routes.tables)
            extra["routes"] = route_fix
            evidence.append({"kind": "routeTables", "value": len(routes.tables)})
            steps = [save]
            for t in route_fix["tables"]:
                steps += [t["inspect"], *t["replace"]]
            steps.append(delete)
            rollback = [recreate, *(t["inspect"] for t in route_fix["tables"])]
            console_steps = [
                first_step,
                "These route tables still send traffic to it: "
                + "; ".join(_describe_table(t) for t in routes.tables)
                + ". Open each one, check what its subnets need, then choose Edit routes and "
                "point each route at another NAT gateway, or remove it if the subnets need no "
                "internet access.",
                wait_step,
                last_step,
            ]
            fix_notes += (
                " Changing a route is your decision: Cloudoptics never changes routes. "
                "replace-route sends the traffic to another NAT gateway (use one in the same "
                "Availability Zone); delete-route removes it. Wait a few days after changing "
                "the routes before you delete the gateway. Keep the Elastic IP if allow-lists "
                "use its address."
            )
        elif routes.status == "checked":
            evidence.append({"kind": "routeTables", "value": 0})
            steps = [save, find_routes, delete]
            rollback = [recreate]
            console_steps = [
                first_step,
                "No route tables send traffic to it (from the last resource scan). To be sure "
                "nothing was added since, open Route tables and search for the gateway's ID.",
                last_step,
            ]
            fix_notes += " Keep the Elastic IP if allow-lists use its address."
        else:
            steps = [
                save,
                find_routes,
                _cli("aws", "ec2", "delete-route", "--route-table-id", "<route-table-id>",
                     "--destination-cidr-block", "0.0.0.0/0", *region),
                delete,
            ]  # fmt: skip
            rollback = [
                recreate,
                _cli("aws", "ec2", "create-route", "--route-table-id", "<route-table-id>",
                     "--destination-cidr-block", "0.0.0.0/0", "--nat-gateway-id",
                     "<new-nat-gateway-id>", *region),
            ]  # fmt: skip
            console_steps = [
                first_step,
                "Open Route tables, search for the gateway's ID and delete each route that "
                "points at it.",
                wait_step,
                last_step,
            ]
            fix_notes += (
                " Wait a few days between removing the routes and deleting the gateway. Keep "
                "the Elastic IP if allow-lists use its address."
            )
            if routes.status == "access_needed":
                fix_notes += (
                    " Update CloudOptics access (Connections) to version 2.0.4 so the next "
                    "scan checks the route tables for you."
                )
        yield Candidate(
            rule_id="R10_idle_nat",
            type="delete_idle_nat_gateway",
            resource=r,
            title=f"Delete idle NAT gateway {gateway} (no traffic in {WINDOW_DAYS} days)",
            current_config={"hourlyUsd": round(hourly, 4), "bytesProcessed": 0},
            recommended_config={"action": "delete"},
            cost_now=hourly * HOURS_PER_MONTH,
            cost_after=0.0,
            basis="effective_rate",
            effort="S",
            reversibility="reversible",
            confidence=confidence,
            confidence_notes=notes,
            risk_factors=[*env_factor(r.tags), *route_factor],
            evidence=evidence,
            rule_config={
                "windowDays": WINDOW_DAYS,
                "stillBilledDays": STILL_BILLED_DAYS,
                "routesFreshDays": ROUTES_FRESH_DAYS,
            },
            console_steps=console_steps,
            fix={"steps": steps, "rollback": rollback, "notes": fix_notes, **extra},
        )


# --- R15: idle VPC interface endpoints (PRD v2 4c, ADR-031) -------------------------------

ENDPOINT_HOURS = "VpcEndpoint-Hours"
ENDPOINT_BYTES = "VpcEndpoint-Bytes"


def idle_vpc_endpoints(ctx: Context, resources: list[Resource]) -> Iterator[Candidate]:
    """Interface endpoints billed by the hour that processed no data in 30 days.

    Pricing (AWS PrivateLink pricing; Amazon VPC billing codes, read 25 Dec 2026): an
    interface endpoint costs an hourly charge per Availability Zone it is in
    (``VpcEndpoint-Hours``, one unit per endpoint-AZ hour) plus a charge per GB processed
    (``VpcEndpoint-Bytes``). With no bytes, deleting it saves the hourly charge:
    monthly saving = (cost billed / hours billed) x hours in a month, where hours billed =
    days billed x 24, so a partly billed first day lowers the rate (conservative), as R10.
    The endpoint must be billed since the first day of the window (as R10): one created
    a few days ago has not shown 30 days without traffic. Endpoints an AWS service manages
    (``RequesterManaged``) are not the customer's to delete: the bill does not say, so the
    fix checks the saved description first.
    """
    found = _window(ctx)
    if found is None:
        return
    ends, lines = found
    hours: dict[tuple[str, str, str], _Billed] = {}
    traffic: dict[tuple[str, str, str], float] = defaultdict(float)
    attributed = False
    for line in lines:
        kind = bare_usage_type(line.usage_type)
        key = (line.account_id, line.region_id, short_id(line.resource_id))
        if kind == ENDPOINT_HOURS:
            hours.setdefault(key, _Billed(*key)).add(line)
        elif kind == ENDPOINT_BYTES:
            traffic[key] += line.quantity
            attributed = True
    if not attributed:
        return  # the bill never names an endpoint for its traffic: idle cannot be told
    for key, b in sorted(hours.items()):
        end = ends[key[0]]
        if traffic.get(key, 0.0) > 0 or b.quantity <= 0 or b.cost <= 0 or not b.days:
            continue
        if max(b.days) < end - timedelta(STILL_BILLED_DAYS):
            continue  # deleted already
        if not _whole_window(b, end):
            continue  # newer than the window
        endpoint = key[2]
        r = _billed_resource(ctx, b, "vpc_endpoint", endpoint, None)
        if ctx.settings.ignores(r.tags):
            continue
        notes: list[str] = []
        confidence = _confidence(len(b.days), notes)
        hours_billed = 24 * len(b.days)
        zones = max(1, round(b.quantity / hours_billed))
        monthly = b.cost / hours_billed * HOURS_PER_MONTH
        region = _region_args(r)
        export = f"{endpoint}.json"
        yield Candidate(
            rule_id="R15_idle_vpc_endpoint",
            type="delete_idle_vpc_endpoint",
            resource=r,
            title=f"Delete unused VPC endpoint {endpoint} (no data in {WINDOW_DAYS} days)",
            current_config={"hourlyUsd": round(b.cost / b.quantity, 4),
                            "availabilityZones": zones, "bytesProcessed": 0},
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
                {"kind": "endpointBytes", "value": 0, "days": WINDOW_DAYS},
                {"kind": "availabilityZones", "value": zones},
                *_evidence(b, end),
            ],
            rule_config={"windowDays": WINDOW_DAYS, "stillBilledDays": STILL_BILLED_DAYS},
            console_steps=[
                "Open the endpoint in the VPC console and note its VPC, service name, subnets, "
                "security groups and whether private DNS names are on. If another AWS service "
                "created and manages it (requester-managed), stop: remove it from that service.",
                "Check that nothing that runs less than once a month (a yearly report, a "
                "disaster-recovery test) needs it.",
                "Choose Actions, then Delete VPC endpoints, and confirm.",
            ],
            fix={
                "steps": [
                    _cli("aws", "ec2", "describe-vpc-endpoints", "--vpc-endpoint-ids", endpoint,
                         *region) + f" > {export}",
                    _cli("aws", "ec2", "delete-vpc-endpoints", "--vpc-endpoint-ids", endpoint,
                         *region),
                ],
                "rollback": [
                    _cli("aws", "ec2", "create-vpc-endpoint", "--vpc-id", "<vpc-id>",
                         "--vpc-endpoint-type", "Interface", "--service-name", "<service-name>",
                         "--subnet-ids", "<subnet-ids>", "--security-group-ids",
                         "<security-group-ids>", "--private-dns-enabled", *region),
                ],
                "notes": f"The first command saves the endpoint's configuration to {export}; "
                "if it shows \"RequesterManaged\": true, stop: an AWS service manages the "
                "endpoint and it is removed from that service. Take the VPC, service name, "
                "subnets and security groups from the file to create it "
                "again. With private DNS names on, calls to that AWS service from the VPC go "
                "back to its public address once the endpoint is gone (through a NAT gateway "
                "or internet gateway, if the subnet has one).",
            },
        )  # fmt: skip


# The AWS rules of this module, in evaluation order (analysis/registry.py; ADR-018).
RULE_SPECS: tuple[RuleSpec, ...] = (
    RuleSpec(
        id="R6b",
        provider="aws",
        rule_ids=("R6b_extended_support",),
        resource_types=frozenset({"eks_cluster", "rds_cluster", "rds_instance"}),
        # 2: each account's window ends on its own newest bill day (#224), which can stop
        # finding a cluster (RULE-FIX-VERIFY: a rule change bumps the version).
        version=2,
        evaluate=extended_support,
    ),
    RuleSpec(
        id="R10",
        provider="aws",
        rule_ids=("R10_idle_nat",),
        resource_types=frozenset({"nat_gateway"}),
        version=3,
        evaluate=idle_nat_gateways,
    ),
    RuleSpec(
        id="R15",
        provider="aws",
        rule_ids=("R15_idle_vpc_endpoint",),
        resource_types=frozenset({"vpc_endpoint"}),
        version=1,
        evaluate=idle_vpc_endpoints,
    ),
)
