"""Seed workspaces with 13 months of synthetic FOCUS cost rows (ADR-028 §3).

    uv run python -m cloudoptics.perf.seed --database-url postgresql://... [options]

What it writes, per workspace, through the tables the bill load writes (``ingestion/service.py
_store``) and the ones the Overview reads, as the connecting role under row-level security
(``app.tenant_id`` set for each workspace, so FORCE RLS is checked on every row):

- ``tenant``, its users (``app_user_sign_in``, the sign-in path; ``dev|<email>`` subjects that
  ``/v1/dev/token`` maps to) and ``membership``; optionally existing users (``--member-email``);
- one AWS ``cloud_connection`` (status ``disconnected`` by default, no bucket: no job ever
  calls AWS for it) and a ``cloud_account`` per AWS account;
- per month: ``ingest_batch`` and ``billing_file`` (as a successful load), ``cost_daily`` rows
  for every day up to today, and a ``cost_reconciliation`` check;
- ``tag_set``, open ``recommendation`` rows, a ``credit_balance`` for workspaces with credits,
  and workspace defaults that turn the weekly digest and anomaly emails off.

Determinism: ids, accounts, cost lines and amounts follow from ``--seed`` alone (amounts vary by
day through md5 of seed, line and day inside PostgreSQL), so two runs write the same rows. One
connection writes every ``cost_daily`` row, month by month in a fixed order (the XL workspace
first; ``--jobs`` connections only make the months), so two runs also lay the table out the same
way on disk and the perf gate's blocks repeat (3a-2c, ADR-028 §4.2).

Safety (ADR-028 §3):

- it never runs where ``CLOUDOPTICS_ENVIRONMENT`` is production, and never on its own (nothing
  in the API or the worker imports it);
- it refuses any database but this machine's unless ``--allow-host`` names that exact host. It
  reads every ``host`` and ``hostaddr`` libpq would use (lists, the query string, PGHOST and
  PGHOSTADDR when the URL leaves them out; a ``service`` is refused), and after connecting
  checks the server it actually reached (``conn.info``);
- a remote seed must say its ``--scale``, makes one month at a time unless ``--jobs`` says
  otherwise, and a plan over 16 million rows needs an explicit ``--max-rows``;
- seeded connections are always ``disconnected``: no job ever calls AWS for them.

``--dry-run`` prints the plan and the estimated size and writes nothing; ``--purge`` deletes the
workspaces this seed made (row-level security applies: the app role may run it) and, where the
role may delete users, the seed's own sign-in users. An unexpected error prints its type only
(CI logs are public).
"""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import queue
import random
import sys
import uuid
from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from itertools import islice
from pathlib import Path
from typing import Any

from cloudoptics.analysis import registry
from cloudoptics.connectors.crypto import get_encryptor
from cloudoptics.ingestion.aggregate import tag_hash
from cloudoptics.ingestion.focus import MAPPING_VERSION, SERVICE_CATEGORY
from cloudoptics.perf import workload
from cloudoptics.perf.workload import Tier
from cloudoptics.platform import logs
from cloudoptics.platform.settings import get_settings

#: Fixed namespace for the seed's ids (uuid5), so a seed always names the same workspaces.
NAMESPACE = uuid.UUID("6f1d7a52-3c1e-4c5e-9a4b-0c0ad0a3a3a3")
#: Workspace names start with this, so a person can tell seeded workspaces apart.
NAME_PREFIX = "Load test"
#: Hosts that are this machine.
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", ""})
#: Rows a plan may have without an explicit --max-rows: 0.33 of every tier (about 13.9 million,
#: RB-24's staging seed) fits, the default 3x plan (37.8 million, about 12.9 GB) does not.
MAX_ROWS_DEFAULT = 16_000_000
#: Months written at once on this machine (each on its own connection).
LOCAL_JOBS_MAX = 4
#: Bytes on disk per ``cost_daily`` row with its four indexes: 12,885,852,160 bytes for
#: 37,800,279 rows after the full 3x seed on PostgreSQL 16 (ADR-028 §6, 24 Dec 2026). Used by
#: --dry-run to estimate the size before anything is written.
ROW_BYTES = 341
#: Monthly growth of spend, weekend dip and day-to-day noise: the shape, not the volume.
GROWTH_PER_MONTH = 0.02
WEEKEND_FACTOR = 0.8
NOISE = 0.2  # amounts vary +-10% a day
SPIKE_SHARE = 0.003  # 0.3% of line-days are 4 times their usual cost (what changed, anomalies)
TAX_SHARE = 0.07
SUPPORT_SHARE = 0.03
SUPPORT_MIN_USD = 100.0
SAVINGS_PLAN_SHARE = 0.12  # Savings Plan fee, as a share of usage, from tier t4 up
CREDIT_SHARE = 0.5  # credits cover half of usage for workspaces with credits
CHARGE_CATEGORIES = frozenset({"Usage", "Purchase", "Tax", "Credit", "Adjustment"})

# Regions a workspace bills in (first = main), and the usage-type prefixes AWS uses for them.
REGIONS = ("eu-west-2", "af-south-1", "us-east-1", "eu-west-1")
REGION_PREFIX = {"eu-west-2": "EUW2-", "af-south-1": "AFS1-", "us-east-1": "", "eu-west-1": "EU-"}
INSTANCE_TYPES = ("t3.medium", "m5.large", "m6i.xlarge", "c6g.large", "r6g.large", "t4g.small")
DB_TYPES = ("db.t3.medium", "db.m6g.large", "db.r6g.large")
CACHE_TYPES = ("cache.t3.small", "cache.m6g.large")
TAG_SETS = (
    (("env", "prod"), ("team", "platform")),
    (("env", "prod"), ("team", "web")),
    (("env", "staging"), ("team", "platform")),
    (("env", "prod"), ("team", "data")),
    (("env", "dev"), ("team", "web")),
    (("env", "staging"), ("team", "data")),
)


@dataclass(frozen=True)
class Service:
    code: str
    name: str
    weight: float  # share of usage, before the random spread
    weekday: bool  # follows traffic, so dips at weekends
    usage_types: tuple[str, ...]  # {p}: region prefix; {i}/{d}/{c}: instance, DB, cache types
    regional: bool = True


# A startup's AWS bill: names and usage types as they appear in CUR 2.0 (product_servicecode,
# product_product_name, line_item_usage_type).
CATALOG: tuple[Service, ...] = (
    Service("AmazonEC2", "Amazon Elastic Compute Cloud", 30, True, (
        "{p}BoxUsage:{i}", "{p}SpotUsage:{i}", "{p}EBS:VolumeUsage.gp3", "{p}EBS:SnapshotUsage",
        "{p}EBS:VolumeP-IOPS.gp3", "{p}NatGateway-Hours", "{p}NatGateway-Bytes",
        "{p}DataTransfer-Regional-Bytes", "{p}PublicIPv4:InUseAddress",
    )),
    Service("AmazonRDS", "Amazon Relational Database Service", 15, False, (
        "{p}InstanceUsage:{d}", "{p}RDS:GP3-Storage", "{p}RDS:ChargedBackupUsage",
        "{p}Aurora:StorageIOUsage",
    )),
    Service("AmazonS3", "Amazon Simple Storage Service", 6, False, (
        "{p}TimedStorage-ByteHrs", "{p}Requests-Tier1", "{p}Requests-Tier2",
        "{p}DataTransfer-Out-Bytes", "{p}TimedStorage-INT-FA-ByteHrs",
    )),
    Service("AmazonECS", "Amazon Elastic Container Service", 5, True, (
        "{p}Fargate-vCPU-Hours:perCPU", "{p}Fargate-GB-Hours",
    )),
    Service("AWSELB", "Elastic Load Balancing", 4, True, ("{p}LoadBalancerUsage", "{p}LCUUsage")),
    Service("AmazonElastiCache", "Amazon ElastiCache", 4, False, ("{p}NodeUsage:{c}",)),
    Service("AmazonCloudWatch", "AmazonCloudWatch", 3, False, (
        "{p}CW:MetricMonitorUsage", "{p}DataProcessing-Bytes", "{p}TimedStorage-ByteHrs",
        "{p}CW:Requests",
    )),
    Service("AWSLambda", "AWS Lambda", 3, True, ("{p}Lambda-GB-Second", "{p}Request")),
    Service("AmazonEKS", "Amazon Elastic Kubernetes Service", 3, False, (
        "{p}AmazonEKS-Hours:perCluster",
    )),
    Service("AmazonDynamoDB", "Amazon DynamoDB", 3, True, (
        "{p}ReadRequestUnits", "{p}WriteRequestUnits", "{p}TimedStorage-ByteHrs",
    )),
    Service("AWSDataTransfer", "AWS Data Transfer", 3, True, (
        "{p}DataTransfer-Out-Bytes", "{p}DataTransfer-In-Bytes", "{p}DataTransfer-Regional-Bytes",
    )),
    Service("AmazonCloudFront", "Amazon CloudFront", 3, True, (
        "EU-DataTransfer-Out-Bytes", "US-DataTransfer-Out-Bytes", "EU-Requests-Tier1",
        "ZA-DataTransfer-Out-Bytes",
    ), regional=False),
    Service("AmazonApiGateway", "Amazon API Gateway", 2, True, (
        "{p}ApiGatewayRequest", "{p}ApiGatewayHttpRequest",
    )),
    Service("AmazonVPC", "Amazon Virtual Private Cloud", 2, False, (
        "{p}VpcEndpoint-Hours", "{p}VpcEndpoint-Bytes",
    )),
    Service("AmazonBedrock", "Amazon Bedrock", 2, True, ("{p}input-tokens", "{p}output-tokens")),
    Service("AmazonSageMaker", "Amazon SageMaker", 2, True, ("{p}Notebk:ml.t3.medium",)),
    Service("AmazonRoute53", "Amazon Route 53", 1, True, ("DNS-Queries",), regional=False),
    Service("awskms", "AWS Key Management Service", 1, False, ("{p}KMS-Keys", "{p}KMS-Requests")),
    Service(
        "AWSSecretsManager", "AWS Secrets Manager", 1, False, ("{p}AWSSecretsManager-Secrets",)
    ),
    Service("AmazonECR", "Amazon EC2 Container Registry (ECR)", 1, False, (
        "{p}TimedStorage-ByteHrs",
    )),
    Service("AmazonSQS", "Amazon Simple Queue Service", 1, True, ("{p}Requests-Tier1",)),
    Service("AmazonSNS", "Amazon Simple Notification Service", 1, True, (
        "{p}Requests-Tier1", "{p}DeliveryAttempts-SMS",
    )),
    Service("AWSCloudTrail", "AWS CloudTrail", 1, False, ("{p}PaidEventsRecorded",)),
    Service("AWSConfig", "AWS Config", 1, False, ("{p}ConfigurationItemRecorded",)),
    Service("AmazonGuardDuty", "Amazon GuardDuty", 1, False, (
        "{p}PaidEventsAnalyzed", "{p}PaidS3DataEventsAnalyzed",
    )),
    Service("awswaf", "AWS WAF", 1, True, ("{p}RequestCount", "{p}WebACL")),
    Service("AWSBackup", "AWS Backup", 1, False, ("{p}WarmStorage-ByteHrs-EBS",)),
    Service("AmazonEFS", "Amazon Elastic File System", 1, False, ("{p}TimedStorage-ByteHrs",)),
)  # fmt: skip


def category(service_code: str) -> str:
    """FOCUS ServiceCategory as the bill load maps it (ingestion/focus.py)."""
    return SERVICE_CATEGORY.get(service_code, "Other")


@dataclass(frozen=True)
class Line:
    """One cost line of a workspace: a key of ``cost_daily`` and its usual amount.

    ``base_usd``: the amount on a usual day (``cadence`` daily) or on the 1st (monthly), in
    the latest month; earlier months are smaller by ``GROWTH_PER_MONTH``."""

    account: str
    service_code: str
    service_name: str
    region: str | None
    usage_type: str | None
    charge_category: str
    tags: tuple[tuple[str, str], ...]
    base_usd: float
    cadence: str = "daily"  # or "monthly" (billed on the 1st: support, hosted zones, tax)
    weekday: bool = False
    effective_ratio: float = 1.0  # effective / billed (Savings Plan cover, unused fee)
    list_ratio: float | None = None  # list / billed, usage only
    unit_price: float | None = None  # billed / quantity, usage only

    @property
    def service_category(self) -> str:
        return category(self.service_code)

    @property
    def tag_hash(self) -> bytes | None:
        return tag_hash(list(self.tags))[0]

    @property
    def key(self) -> tuple[Any, ...]:
        return (
            self.account,
            self.service_code,
            self.region,
            self.usage_type,
            self.charge_category,
            self.tags,
        )


@dataclass(frozen=True)
class Workspace:
    seed: int
    index: int
    tier: Tier
    credits: bool

    @property
    def tenant_id(self) -> uuid.UUID:
        return uuid.uuid5(NAMESPACE, f"{self.seed}:tenant:{self.index}")

    @property
    def connection_id(self) -> uuid.UUID:
        return uuid.uuid5(NAMESPACE, f"{self.seed}:connection:{self.index}")

    @property
    def name(self) -> str:
        return f"{NAME_PREFIX} {self.tier.name} {self.index:04d} (seed {self.seed})"

    @property
    def accounts(self) -> tuple[str, ...]:
        rng = random.Random(f"{self.seed}:accounts:{self.index}")  # noqa: S311 - test data, not security
        out: list[str] = []
        while len(out) < self.tier.accounts:
            acct = f"{rng.randrange(10**11, 10**12):012d}"
            if acct not in out:
                out.append(acct)
        return tuple(out)

    @property
    def users(self) -> tuple[str, ...]:
        return tuple(
            f"load-s{self.seed}-w{self.index:04d}-u{k}@example.com" for k in range(self.tier.users)
        )


def external_id(ws: Workspace) -> str:
    """The seeded connection's External ID: never used with AWS (the connection stays
    disconnected), stored encrypted like the app's own."""
    return f"cloudoptics-load-test-{uuid.uuid5(NAMESPACE, f'{ws.seed}:external:{ws.index}')}"


def plan(seed: int, *, scale: float = 1.0, factor: int = 3, xl: int = 1) -> list[Workspace]:
    """The workspaces of ``factor`` times expected volume, each tier scaled by ``scale``
    (at least one per tier when ``scale`` > 0), plus ``xl`` XL workspaces (ADR-028 §2)."""
    if scale < 0 or factor < 1 or xl < 0:
        raise ValueError("scale must be >= 0, factor >= 1 and xl >= 0")
    per_tier = workload.expected_workspaces() * factor // workload.TIERS
    count = 0 if scale == 0 else max(1, round(per_tier * scale))
    tiers = [t for t in workload.tiers() for _ in range(count)] + [workload.xl_tier()] * xl
    rng = random.Random(f"{seed}:credits")  # noqa: S311 - test data, not security
    return [
        Workspace(seed, i, t, rng.random() < workload.CREDITS_SHARE) for i, t in enumerate(tiers)
    ]


def _monthly_lines(ws: Workspace, usage_month: float) -> list[Line]:
    """Charges AWS bills on the 1st: Business support (from tier t3), Route 53 hosted zones
    and the month's tax, on the management account."""
    acct = ws.accounts[0]
    spend = float(ws.tier.spend_usd_month)
    lines = [
        Line(acct, "AmazonRoute53", "Amazon Route 53", None, "HostedZone", "Usage", (),
             0.5 * len(ws.accounts), "monthly", list_ratio=1.0, unit_price=0.5),
        Line(acct, "AWSTax", "Tax", None, None, "Tax", (), TAX_SHARE * spend, "monthly"),
    ]  # fmt: skip
    if ws.tier.name not in ("t1", "t2"):
        support = max(SUPPORT_MIN_USD, SUPPORT_SHARE * usage_month)
        lines.append(
            Line(acct, "AWSSupportBusiness", "AWS Support (Business)", None, "Business",
                 "Usage", (), support, "monthly", list_ratio=1.0)
        )  # fmt: skip
    return lines


def _candidates(ws: Workspace, rng: random.Random) -> list[tuple[float, Line]]:
    """Every usage line the workspace could have, with its weight."""
    regions = REGIONS[: min(len(REGIONS), 1 + len(ws.accounts) // 4)]
    tags = TAG_SETS[: min(len(TAG_SETS), 1 + len(ws.accounts) // 3)]
    account_weight = [1.0 / (k + 1) for k in range(len(ws.accounts))]  # prod account first
    out: list[tuple[float, Line]] = []
    for a, acct in enumerate(ws.accounts):
        for svc in CATALOG:
            for region in regions if svc.regional else (None,):
                prefix = REGION_PREFIX[region] if region else ""
                for template in svc.usage_types:
                    for usage in _expand(template.replace("{p}", prefix)):
                        for tagset in ((), *tags):
                            w = account_weight[a] * svc.weight / len(svc.usage_types)
                            line = Line(
                                acct, svc.code, svc.name, region, usage, "Usage", tagset,
                                0.0, weekday=svc.weekday, list_ratio=1.08,
                                unit_price=round(rng.uniform(0.005, 0.5), 4),
                            )  # fmt: skip
                            out.append((w, line))
    return out


def _expand(template: str) -> list[str]:
    for marker, values in (("{i}", INSTANCE_TYPES), ("{d}", DB_TYPES), ("{c}", CACHE_TYPES)):
        if marker in template:
            return [template.replace(marker, v) for v in values]
    return [template]


def lines(ws: Workspace) -> list[Line]:
    """The workspace's cost lines: exactly ``tier.lines_per_day`` daily lines (usage, plus a
    Savings Plan fee from tier t4 and credits where the workspace has them), then the monthly
    lines. Amounts add up to the tier's monthly spend in the latest month."""
    rng = random.Random(f"{ws.seed}:lines:{ws.index}")  # noqa: S311 - test data, not security
    n = ws.tier.lines_per_day
    special: list[Line] = []
    if ws.tier.name in ("t4", "t5", "xl"):
        special.append(
            Line(ws.accounts[0], "ComputeSavingsPlans", "Savings Plans for AWS Compute usage",
                 None, "ComputeSP:1yrNoUpfront", "Purchase", (), 0.0, effective_ratio=0.03)
        )  # fmt: skip
    if ws.credits:
        special.extend(
            Line(acct, "AmazonEC2", "Amazon Elastic Compute Cloud", None, None, "Credit", (), 0.0)
            for acct in ws.accounts[: max(1, min(len(ws.accounts), n // 20))]
        )
    usage_count = n - len(special)
    # Weighted sampling without replacement (Efraimidis-Spirakis): the heaviest lines are the
    # likeliest, as on a real bill, and the pick is fixed by the seed.
    cands = _candidates(ws, rng)
    keys = ((rng.random() ** (1.0 / w), i) for i, (w, _) in enumerate(cands))
    scored = sorted(keys, reverse=True)
    picked = [cands[i][1] for _, i in scored[:usage_count]]
    # A few lines carry most of the cost (log-normal spread), weighted by the service's share.
    weights = [rng.lognormvariate(0.0, 1.2) for _ in picked]
    monthly_preview = _monthly_lines(ws, 0.0)
    fixed = sum(m.base_usd for m in monthly_preview if m.service_code != "AWSSupportBusiness")
    support = 0.0 if ws.tier.name in ("t1", "t2") else 1.0
    spend = float(ws.tier.spend_usd_month)
    # usage + support share + fee = spend - fixed; support = max(min, share * usage)
    fee_share = SAVINGS_PLAN_SHARE if special and special[0].charge_category == "Purchase" else 0
    usage_month = (spend - fixed) / (1 + support * SUPPORT_SHARE + fee_share)
    if support and SUPPORT_SHARE * usage_month < SUPPORT_MIN_USD:
        usage_month = (spend - fixed - SUPPORT_MIN_USD) / (1 + fee_share)
    daily_usage = usage_month / 30.4
    total_w = sum(weights)
    usage = [
        _with(line, base_usd=round(daily_usage * w / total_w, 6))
        for line, w in zip(picked, weights, strict=True)
    ]
    out: list[Line] = []
    for s in special:
        if s.charge_category == "Purchase":
            out.append(_with(s, base_usd=round(daily_usage * fee_share, 6)))
        else:
            share = 1.0 / sum(1 for x in special if x.charge_category == "Credit")
            out.append(_with(s, base_usd=round(-CREDIT_SHARE * daily_usage * share, 6)))
    if fee_share:  # compute usage covered by the Savings Plan costs less (amortised)
        usage = [
            _with(u, effective_ratio=0.75) if u.service_code in ("AmazonEC2", "AWSLambda") else u
            for u in usage
        ]
    return usage + out + _monthly_lines(ws, usage_month)


def _with(line: Line, **changes: Any) -> Line:
    return replace(line, **changes)


def month_starts(today: date, months: int = workload.MONTHS) -> list[date]:
    """First days of the ``months`` months ending with ``today``'s, oldest first."""
    out: list[date] = []
    first = today.replace(day=1)
    for _ in range(months):
        out.append(first)
        first = (first - timedelta(days=1)).replace(day=1)
    return sorted(out)


def month_end(first: date) -> date:
    return (first + timedelta(days=32)).replace(day=1) - timedelta(days=1)


def trend(month_index: int, months: int) -> float:
    """Spend in month ``month_index`` (0 = oldest) relative to the latest month."""
    return float((1 + GROWTH_PER_MONTH) ** (month_index - (months - 1)))


def estimated_rows(workspaces: Sequence[Workspace], today: date) -> int:
    starts = month_starts(today)
    days = (today - starts[0]).days + 1
    return sum(w.tier.lines_per_day * days + 3 * len(starts) for w in workspaces)


# --- safety -----------------------------------------------------------------------------------


class RefusedError(SystemExit):
    pass


def _environment() -> str:
    return get_settings().environment


def _split(value: str | None) -> list[str]:
    """libpq's comma-separated list of hosts or addresses (one empty item when unset)."""
    return [item.strip() for item in (value or "").split(",")]


def _is_local_address(addr: str) -> bool:
    try:
        return ipaddress.ip_address(addr).is_loopback
    except ValueError:
        return False


def _is_socket(host: str) -> bool:
    """A Unix-domain socket directory (or an abstract socket), as libpq reads ``host``."""
    return host.startswith(("/", "@"))


def check_target(url: str, allow_host: str | None) -> str:
    """The database host, if seeding it is allowed: this machine, or exactly ``allow_host``.

    Reads the URL as libpq does (psycopg ``conninfo_to_dict``): every item of ``host`` and of
    ``hostaddr`` (libpq connects to ``hostaddr`` when it is set; ``host`` is then only a name),
    and PGHOST and PGHOSTADDR where the URL leaves them out, since libpq fills unset
    parameters from them (PostgreSQL docs 34.1, 34.15). A ``service`` (or PGSERVICE) can name
    any host, so it is refused."""
    from psycopg.conninfo import conninfo_to_dict

    refuse = (
        "refusing to seed a database that is not on this machine; pass --allow-host with "
        "the exact host to seed a staging-like database (docs/11g RB-24)"
    )
    try:
        params = conninfo_to_dict(_psycopg_url(url))
    except Exception as exc:  # psycopg.ProgrammingError: not a connection string
        raise RefusedError("refusing: the database URL is not a valid connection string") from exc
    if params.get("service") or os.environ.get("PGSERVICE"):
        raise RefusedError("refusing: a service file can name any host; give the host itself")
    host_value = str(params.get("host") or os.environ.get("PGHOST") or "")
    addr_value = str(params.get("hostaddr") or os.environ.get("PGHOSTADDR") or "")
    hosts, addrs = _split(host_value), _split(addr_value)
    allowed = {allow_host} if allow_host else set()
    for host in hosts:
        if host in LOCAL_HOSTS or _is_socket(host) or host in allowed:
            continue
        raise RefusedError(refuse)
    for addr in addrs:
        if addr == "" or _is_local_address(addr) or addr in allowed:
            continue
        raise RefusedError(refuse)
    named = [h for h in hosts if h]
    return named[0] if named else ""


def check_connected(info: Any, allow_host: str | None) -> None:
    """The server libpq actually reached (``conn.info``; ``host`` is the name it was given,
    ``hostaddr`` the address it connected to, empty for a Unix-domain socket). Without
    ``--allow-host`` that is a loopback address or a socket; with it, the named host."""
    host, addr = str(info.host or ""), str(info.hostaddr or "")
    if allow_host is not None:
        if host == allow_host:
            return
    elif _is_local_address(addr) or (addr == "" and _is_socket(host)):
        return
    raise RefusedError("refusing: the connection reached a server that is not the one allowed")


def connect_checked(url: str, allow_host: str | None) -> Any:
    """A connection (autocommit) that ``check_connected`` has passed; closed otherwise."""
    import psycopg

    conn = psycopg.connect(_psycopg_url(url), autocommit=True)
    try:
        check_connected(conn.info, allow_host)
    except BaseException:
        conn.close()
        raise
    return conn


def plan_jobs(jobs: int | None, *, local: bool) -> int:
    """Months made at once (one connection writes them all): as given, else up to 4 on this
    machine and 1 elsewhere (``os.cpu_count()`` counts the system's CPUs, in a container the
    host's: Python docs)."""
    if jobs is not None:
        return jobs
    return min(LOCAL_JOBS_MAX, os.cpu_count() or 1) if local else 1


# --- writing ------------------------------------------------------------------------------------

SCOPE = "SELECT set_config('app.tenant_id', %(t)s, true), set_config('app.user_id', '', true)"
TENANT_EXISTS = "SELECT EXISTS (SELECT 1 FROM tenant WHERE id = %(t)s)"
BATCH_EXISTS = "SELECT EXISTS (SELECT 1 FROM ingest_batch WHERE id = %(b)s)"
INSERT_TENANT = (
    "INSERT INTO tenant (id, name, country_code, display_currency, time_zone) "
    "VALUES (%(t)s, %(name)s, 'NG', %(currency)s, 'Africa/Lagos')"
)
SIGN_IN = "SELECT id FROM app_user_sign_in(%(id)s, %(sub)s, %(email)s, %(name)s, true)"
FIND_USER = "SELECT id FROM app_user WHERE email = %(email)s"
INSERT_MEMBERSHIP = (
    "INSERT INTO membership (tenant_id, user_id, role) VALUES (%(t)s, %(u)s, %(role)s) "
    "ON CONFLICT DO NOTHING"
)
INSERT_PREFERENCES = (
    "INSERT INTO notification_preference (tenant_id, user_id, kind, email) "
    "VALUES (%(t)s, NULL, 'weekly_digest', false), (%(t)s, NULL, 'anomaly_alert', false)"
)
INSERT_CONNECTION = (
    "INSERT INTO cloud_connection (id, tenant_id, provider, provider_account_id, account_type, "
    "role_arn, external_id_enc, stack_name, create_cur_export, status, last_error) "
    "VALUES (%(c)s, %(t)s, 'aws', %(acct)s, %(type)s, %(arn)s, %(secret)s, "
    "'cloudoptics-access', false, 'disconnected', %(error)s)"
)
# The same columns as ingestion/service.py _store (test_perf_seed checks they stay the same).
INSERT_ACCOUNT = (
    "INSERT INTO cloud_account (id, tenant_id, connection_id, provider, provider_account_id, "
    "name, account_type) VALUES (%(id)s, %(t)s, %(c)s, 'aws', %(acct)s, %(name)s, %(type)s)"
)
INSERT_TAG_SET = (
    "INSERT INTO tag_set (tenant_id, hash, tags) VALUES (%(t)s, %(h)s, %(tags)s) "
    "ON CONFLICT DO NOTHING"
)
INSERT_BATCH = (
    "INSERT INTO ingest_batch (id, tenant_id, connection_id, billing_period, export_version, "
    "manifest_key, mapping_version, status, row_count, checks, error_code, reload) "
    "VALUES (%(id)s, %(t)s, %(c)s, %(p)s, %(v)s, %(key)s, %(mv)s, 'succeeded', %(rows)s, "
    "'[]', NULL, false)"
)
INSERT_FILE = (
    "INSERT INTO billing_file (id, tenant_id, connection_id, batch_id, billing_period, "
    "export_version, object_key, sha256, size_bytes, row_count, status) VALUES (%(id)s, %(t)s, "
    "%(c)s, %(b)s, %(p)s, %(v)s, %(key)s, %(sha)s, %(size)s, %(rows)s, 'aggregated')"
)
CREATE_LINES = (
    "CREATE TEMP TABLE IF NOT EXISTS seed_line (line_no int, account text, service_code text, "
    "service_name text, service_category text, region text, usage_type text, "
    "charge_category text, tag_hash bytea, base float8, cadence text, weekday boolean, "
    "eff_ratio numeric, list_ratio numeric, unit_price numeric) ON COMMIT DELETE ROWS"
)
COPY_LINES = (
    "COPY seed_line (line_no, account, service_code, service_name, service_category, region, "
    "usage_type, charge_category, tag_hash, base, cadence, weekday, eff_ratio, list_ratio, "
    "unit_price) FROM STDIN"
)
# A month's cost rows are made in a temporary table with cost_daily's own column types, on
# whichever connection makes them (a job's, or the writer's with one job), and only the writing
# connection copies them into cost_daily (INSERT_COST_DAILY), so the table's layout never
# depends on timing (3a-2c).
CREATE_MONTH = """
CREATE TEMP TABLE IF NOT EXISTS seed_cost ON COMMIT DELETE ROWS AS
SELECT tenant_id, connection_id, provider, usage_date, billing_period, provider_account_id,
       service_code, service_name, service_category, region_id, usage_type, charge_category,
       tag_set_hash, billed_cost_usd, effective_cost_usd, net_cost_usd, list_cost_usd,
       usage_quantity, data_version
FROM cost_daily WITH NO DATA
"""
# One month of rows from the lines: daily lines every day up to the last, monthly ones on the
# 1st. Two 32-bit numbers from md5(seed, line, day) give the day's noise and the rare spike.
# The day's amount is worked out once per row in the inner query (OFFSET 0 stops the planner
# from copying the expression into each column that uses it, which made seeding 3-5x slower),
# in double precision, and rounded once to numeric.
MAKE_MONTH = """
INSERT INTO seed_cost (tenant_id, connection_id, provider, usage_date, billing_period,
    provider_account_id, service_code, service_name, service_category, region_id, usage_type,
    charge_category, tag_set_hash, billed_cost_usd, effective_cost_usd, net_cost_usd,
    list_cost_usd, usage_quantity, data_version)
SELECT %(t)s, %(c)s, 'aws', x.day, %(p)s, x.account, x.service_code, x.service_name,
       x.service_category, x.region, x.usage_type, x.charge_category, x.tag_hash,
       x.billed, round(x.billed * x.eff_ratio, 6), round(x.billed * x.eff_ratio, 6),
       round(x.billed * x.list_ratio, 6), round(x.billed / x.unit_price, 6), %(v)s
FROM (
    SELECT k.account, k.service_code, k.service_name, k.service_category, k.region,
           k.usage_type, k.charge_category, k.tag_hash, k.eff_ratio, k.list_ratio,
           k.unit_price, d.day,
           round(CAST(k.base * CAST(%(trend)s AS float8) * CASE WHEN k.cadence = 'monthly' THEN 1
                 ELSE (CASE WHEN k.weekday AND extract(isodow FROM d.day) >= 6
                            THEN CAST(%(weekend)s AS float8) ELSE 1 END)
                      * (1 - CAST(%(noise)s AS float8) / 2 + CAST(%(noise)s AS float8) * r.u)
                      * (CASE WHEN r.s < CAST(%(spike)s AS float8) THEN 4 ELSE 1 END)
                 END AS numeric), 6) AS billed
    FROM seed_line k
    CROSS JOIN LATERAL (SELECT CAST(g AS date) AS day
                        FROM generate_series(CAST(%(p)s AS date), CAST(%(last)s AS date),
                                             interval '1 day') g) d
    CROSS JOIN LATERAL (
        SELECT CAST(CAST(CAST(('x' || substr(h.m, 1, 8)) AS bit(32)) AS bigint) AS float8)
                   / 4294967296 AS u,
               CAST(CAST(CAST(('x' || substr(h.m, 9, 8)) AS bit(32)) AS bigint) AS float8)
                   / 4294967296 AS s
        FROM (SELECT md5(%(seed)s || ':' || k.line_no || ':' || d.day) AS m OFFSET 0) h
        OFFSET 0) r
    WHERE k.cadence = 'daily' OR d.day = CAST(%(p)s AS date)
    OFFSET 0
) x
"""
# A made month leaves a job's connection and reaches the writer's in COPY's binary format: both
# ends are seed_cost, made by CREATE_MONTH on the same server, so the types match exactly, as
# binary COPY needs, and the writer reads it 4-5 times faster than text (local, one XL month).
COPY_MONTH_OUT = "COPY seed_cost TO STDOUT (FORMAT binary)"
COPY_MONTH_IN = "COPY seed_cost FROM STDIN (FORMAT binary)"
# The same columns as ingestion/service.py _store (test_perf_seed checks they stay the same).
# seed_cost, just filled by this session, is scanned in the order it was written, and cost_daily
# is written by this statement only, on one connection.
INSERT_COST_DAILY = """
INSERT INTO cost_daily (tenant_id, connection_id, provider, usage_date, billing_period,
    provider_account_id, service_code, service_name, service_category, region_id, usage_type,
    charge_category, tag_set_hash, billed_cost_usd, effective_cost_usd, net_cost_usd,
    list_cost_usd, usage_quantity, data_version)
SELECT tenant_id, connection_id, provider, usage_date, billing_period, provider_account_id,
       service_code, service_name, service_category, region_id, usage_type, charge_category,
       tag_set_hash, billed_cost_usd, effective_cost_usd, net_cost_usd, list_cost_usd,
       usage_quantity, data_version
FROM seed_cost
"""
INSERT_RECONCILIATION = """
INSERT INTO cost_reconciliation (tenant_id, connection_id, billing_period, export_version,
    through_date, status, cur_total_usd, reference_usd, difference_pct, accounts)
SELECT %(t)s, %(c)s, %(p)s, %(v)s, %(last)s, 'ok', sum(billed_cost_usd),
       round(sum(billed_cost_usd) * 1.001, 2), 0.1, '[]'
FROM cost_daily WHERE connection_id = %(c)s AND billing_period = %(p)s
"""
# One registered rule of each of R1 to R8, stored at its version by the engine as it is, as the
# engine would store them: verification reads other rule IDs or versions as found by a changed
# rule (RULE-FIX-VERIFY; review of #269, round 1: N6).
SEEDED_RULES = (
    "R1_unattached_ebs", "R2_idle_eip", "R3_gp2_gp3", "R4_idle_ec2", "R5_rightsize_ec2",
    "R6_newer_generation", "R7_schedule_ec2", "R8_savings_plan",
)  # fmt: skip
INSERT_RECOMMENDATIONS = """
INSERT INTO recommendation (id, tenant_id, fingerprint, type, rule_id, rule_version,
    rule_config, generation_id, provider_account_id, region_id, resource_id, title,
    cost_now_usd_month, cost_after_usd_month, savings_basis, effort,
    reversibility, risk_score, risk_level, confidence, priority_score, status, engine_version)
SELECT CAST(md5(%(t)s || ':rec:' || n) AS uuid), CAST(%(t)s AS uuid),
       'aws:' || (CAST(%(rules)s AS text[]))[n %% 8 + 1] || ':seed:' || n,
       'rightsize', (CAST(%(rules)s AS text[]))[n %% 8 + 1],
       (CAST(%(versions)s AS int[]))[n %% 8 + 1], '{}', 1, %(acct)s, 'eu-west-2',
       'i-' || substr(md5(%(t)s || ':' || n), 1, 17), 'Seeded recommendation ' || n,
       30 + n %% 200, 20 + n %% 100, 'effective_rate', 'S', 'reversible',
       20, 'low', 'high', 100 - n %% 100,
       (ARRAY['new', 'new', 'assigned', 'in_progress', 'done', 'verified'])[n %% 6 + 1],
       %(engine)s
FROM generate_series(1, %(n)s) n
"""
INSERT_CREDIT_BALANCE = (
    "INSERT INTO credit_balance (id, tenant_id, amount_usd, as_of, note) "
    "VALUES (%(id)s, %(t)s, %(amount)s, %(as_of)s, 'load test seed')"
)
# Only a workspace the seeder named: its id comes from the seed (uuid5), and the name is checked
# too, so a purge can never take a real workspace.
DELETE_TENANT = "DELETE FROM tenant WHERE id = %(t)s AND name = %(name)s"


@dataclass
class Result:
    seeded: list[Workspace] = field(default_factory=list)
    skipped: list[Workspace] = field(default_factory=list)
    rows: int = 0


def _copy_lines(cur: Any, rows: list[Line]) -> None:
    with cur.copy(COPY_LINES) as copy:
        for i, ln in enumerate(rows):
            copy.write_row(
                (
                    i, ln.account, ln.service_code, ln.service_name, ln.service_category,
                    ln.region, ln.usage_type, ln.charge_category, ln.tag_hash, ln.base_usd,
                    ln.cadence, ln.weekday, ln.effective_ratio, ln.list_ratio, ln.unit_price,
                )
            )  # fmt: skip


def _seed_header(
    conn: Any,
    ws: Workspace,
    all_lines: list[Line],
    today: date,
    *,
    users: bool,
    members: Sequence[str],
) -> bool:
    """The workspace, its people, connection, accounts, tag sets, recommendations and credit
    balance, in one transaction. False (and nothing written) if the workspace exists."""
    t = str(ws.tenant_id)
    c = str(ws.connection_id)
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(SCOPE, {"t": t})
        if cur.execute(TENANT_EXISTS, {"t": t}).fetchone()[0]:
            return False
        cur.execute(
            INSERT_TENANT,
            {"t": t, "name": ws.name, "currency": "NGN" if ws.index % 2 else "USD"},
        )
        cur.execute(INSERT_PREFERENCES, {"t": t})
        member_ids: list[tuple[str, str]] = []
        if users:
            for k, email in enumerate(ws.users):
                uid = uuid.uuid5(NAMESPACE, f"{ws.seed}:user:{email}")
                row = cur.execute(
                    SIGN_IN,
                    {"id": uid, "sub": f"dev|{email}", "email": email, "name": "Load Test"},
                ).fetchone()
                member_ids.append((str(row[0]), "admin" if k == 0 else "viewer"))
        for email in members:
            found = cur.execute(FIND_USER, {"email": email}).fetchone()
            if found is None:
                raise RefusedError("a --member-email has not signed in yet (no user row)")
            member_ids.append((str(found[0]), "viewer"))
        for member, role in member_ids:
            cur.execute(INSERT_MEMBERSHIP, {"t": t, "u": member, "role": role})
        accounts = ws.accounts
        cur.execute(
            INSERT_CONNECTION,
            {
                "c": c,
                "t": t,
                "acct": accounts[0],
                "type": "management" if len(accounts) > 1 else "standalone",
                "arn": f"arn:aws:iam::{accounts[0]}:role/CloudopticsReadOnly",
                # The app's encryptor: the local key here and in CI, KMS on staging. The
                # re-encryption job and the setup page then treat it like any other.
                "secret": get_encryptor().encrypt(external_id(ws), ws.tenant_id),
                "error": json.dumps({"code": "load_test_seed"}),
            },
        )
        for k, acct in enumerate(accounts):
            cur.execute(
                INSERT_ACCOUNT,
                {
                    "id": uuid.uuid5(NAMESPACE, f"{t}:account:{acct}"),
                    "t": t,
                    "c": c,
                    "acct": acct,
                    "name": "management" if k == 0 else f"workload-{k}",
                    "type": ("management" if len(accounts) > 1 else "standalone")
                    if k == 0
                    else "member",
                },
            )
        for tags in sorted({ln.tags for ln in all_lines if ln.tags}):
            h, pairs = tag_hash(list(tags))
            cur.execute(INSERT_TAG_SET, {"t": t, "h": h, "tags": json.dumps(pairs)})
        versions = registry.rule_versions()
        cur.execute(
            INSERT_RECOMMENDATIONS,
            {"t": t, "acct": accounts[0], "n": ws.tier.open_recommendations,
             "rules": list(SEEDED_RULES), "versions": [versions[r] for r in SEEDED_RULES],
             "engine": registry.ENGINE_VERSION},
        )  # fmt: skip
        if ws.credits:
            monthly_credit = sum(-ln.base_usd for ln in all_lines if ln.charge_category == "Credit")
            cur.execute(
                INSERT_CREDIT_BALANCE,
                {"id": uuid.uuid5(NAMESPACE, f"{t}:credit"), "t": t,
                 "amount": round(monthly_credit * 30.4 * (2 + ws.index % 6), 2),
                 "as_of": today - timedelta(days=10)},
            )  # fmt: skip
    return True


def _month(ws: Workspace, today: date, i: int) -> tuple[date, date, str, uuid.UUID]:
    """Month ``i``'s first and last day (today, in the current month), data version and batch."""
    first = month_starts(today)[i]
    version = f"seed-{ws.seed}-{first:%Y%m}"
    return (
        first,
        min(month_end(first), today),
        version,
        uuid.uuid5(NAMESPACE, f"{ws.tenant_id}:batch:{first}"),
    )


def _fill_month(
    cur: Any, ws: Workspace, all_lines: list[Line], today: date, i: int, months: int
) -> None:
    """Make month ``i``'s cost rows in this connection's ``seed_cost`` (emptied at commit)."""
    first, last, version, _ = _month(ws, today, i)
    cur.execute(CREATE_LINES)
    _copy_lines(cur, all_lines)
    cur.execute(CREATE_MONTH)
    cur.execute(
        MAKE_MONTH,
        {"t": str(ws.tenant_id), "c": str(ws.connection_id), "p": first, "last": last,
         "v": version, "seed": str(ws.seed), "trend": trend(i, months),
         "weekend": WEEKEND_FACTOR, "noise": NOISE, "spike": SPIKE_SHARE},
    )  # fmt: skip


def _make_month(
    conn: Any, ws: Workspace, all_lines: list[Line], today: date, i: int, months: int
) -> list[bytes] | None:
    """Month ``i``'s cost rows made on a job's connection and copied out (binary COPY) for the
    writer, or None if that month is already there. Nothing is written here."""
    *_, batch = _month(ws, today, i)
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(SCOPE, {"t": str(ws.tenant_id)})
        if cur.execute(BATCH_EXISTS, {"b": batch}).fetchone()[0]:
            return None
        _fill_month(cur, ws, all_lines, today, i, months)
        with cur.copy(COPY_MONTH_OUT) as copy:
            return [bytes(chunk) for chunk in copy]


def _seed_month(
    conn: Any,
    ws: Workspace,
    all_lines: list[Line],
    today: date,
    i: int,
    months: int,
    made: list[bytes] | None = None,
) -> int:
    """One month's bill (batch, file, ``cost_daily`` rows, reconciliation) in one transaction
    on the writing connection; returns the rows written, 0 if that month is already there.
    ``made`` is the month a job made (``_make_month``); without it the month is made here."""
    t = str(ws.tenant_id)
    c = str(ws.connection_id)
    first, last, version, batch = _month(ws, today, i)
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(SCOPE, {"t": t})
        if cur.execute(BATCH_EXISTS, {"b": batch}).fetchone()[0]:
            return 0
        days = (last - first).days + 1
        n = len([ln for ln in all_lines if ln.cadence == "daily"]) * days + sum(
            1 for ln in all_lines if ln.cadence == "monthly"
        )
        key = f"load-seed/{first:%Y%m}/{version}"
        cur.execute(
            INSERT_BATCH,
            {"id": batch, "t": t, "c": c, "p": first, "v": version,
             "key": f"{key}/manifest.json", "mv": MAPPING_VERSION, "rows": n * 8},
        )  # fmt: skip
        cur.execute(
            INSERT_FILE,
            {"id": uuid.uuid5(NAMESPACE, f"{t}:file:{first}"), "t": t, "c": c, "b": batch,
             "p": first, "v": version, "key": f"{key}/part-00001.snappy.parquet",
             "sha": hashlib.sha256(key.encode()).hexdigest(), "size": n * 120,
             "rows": n * 8},
        )  # fmt: skip
        if made is None:
            _fill_month(cur, ws, all_lines, today, i, months)
        else:
            cur.execute(CREATE_MONTH)
            with cur.copy(COPY_MONTH_IN) as copy:
                for chunk in made:
                    copy.write(chunk)
        cur.execute(INSERT_COST_DAILY)
        rows = int(cur.rowcount)
        cur.execute(INSERT_RECONCILIATION, {"t": t, "c": c, "p": first, "v": version, "last": last})
    return rows


def write_order(workspaces: Sequence[Workspace]) -> list[Workspace]:
    """The XL workspaces first, then the plan's order. On staging the XL workspace is then the
    oldest data written, so the gigabytes written after it most likely push it out of the
    database's memory before RB-24 step 9 reads it cold (ADR-028 §7.3)."""
    return sorted(workspaces, key=lambda ws: ws.tier.name != "xl")


def seed(
    conn: Any,
    workspaces: Sequence[Workspace],
    today: date,
    *,
    users: bool = True,
    members: Sequence[str] = (),
    progress: Callable[[Workspace, int], None] | None = None,
    connect: Callable[[], Any] | None = None,
    jobs: int = 1,
) -> Result:
    """Write the workspaces through ``conn``, in ``write_order``, a month at a time (each its
    own transaction). With ``connect`` and ``jobs`` > 1 the months are made on that many extra
    connections at once, at most ``2 * jobs`` ahead, and still written by ``conn`` alone in the
    same order: one connection writing in a fixed order lays ``cost_daily`` out the same way on
    every seed, where four writing at once did not (3a-2c). Whatever already exists is left
    alone, so an interrupted seed can be re-run."""
    result = Result()
    months = len(month_starts(today))
    work: list[tuple[Workspace, list[Line], int]] = []
    created: dict[uuid.UUID, bool] = {}
    for ws in write_order(workspaces):
        all_lines = lines(ws)
        created[ws.tenant_id] = _seed_header(
            conn, ws, all_lines, today,
            users=users, members=members,
        )  # fmt: skip
        work += [(ws, all_lines, i) for i in range(months)]
    written: dict[uuid.UUID, int] = dict.fromkeys(created, 0)
    remaining = dict.fromkeys(created, months)
    by_id = {ws.tenant_id: ws for ws in workspaces}

    def done(tenant_id: uuid.UUID, rows: int) -> None:
        """Count a month; a workspace is reported once its last month is written."""
        written[tenant_id] += rows
        remaining[tenant_id] -= 1
        if remaining[tenant_id]:
            return
        ws, n = by_id[tenant_id], written[tenant_id]
        (result.seeded if created[tenant_id] or n else result.skipped).append(ws)
        result.rows += n
        if progress is not None:
            progress(ws, n)

    if connect is None or jobs <= 1:
        for ws, all_lines, i in work:
            done(ws.tenant_id, _seed_month(conn, ws, all_lines, today, i, months))
    else:
        spare: queue.SimpleQueue[Any] = queue.SimpleQueue()
        opened = [connect() for _ in range(jobs)]
        for extra in opened:
            spare.put(extra)

        def make(unit: tuple[Workspace, list[Line], int]) -> list[bytes] | None:
            extra = spare.get()
            try:
                return _make_month(extra, unit[0], unit[1], today, unit[2], months)
            finally:
                spare.put(extra)

        units = iter(work)
        try:
            with ThreadPoolExecutor(max_workers=jobs) as pool:
                ahead = deque((u, pool.submit(make, u)) for u in islice(units, 2 * jobs))
                try:
                    while ahead:
                        (ws, all_lines, i), making = ahead.popleft()
                        rows = _seed_month(conn, ws, all_lines, today, i, months, making.result())
                        done(ws.tenant_id, rows)
                        ahead.extend((u, pool.submit(make, u)) for u in islice(units, 1))
                except BaseException:
                    for _, making in ahead:
                        making.cancel()
                    raise
        finally:
            for extra in opened:
                extra.close()
    return result


def purge(conn: Any, workspaces: Sequence[Workspace]) -> int:
    """Delete the seeded workspaces (everything in them goes with the workspace)."""
    deleted = 0
    for ws in workspaces:
        with conn.transaction(), conn.cursor() as cur:
            cur.execute(SCOPE, {"t": str(ws.tenant_id)})
            cur.execute(DELETE_TENANT, {"t": str(ws.tenant_id), "name": ws.name})
            deleted += cur.rowcount
    return deleted


def kept_users_note(workspaces: Sequence[Workspace]) -> str:
    """What a purge leaves: the seed's own sign-in users (local and CI seeds; staging's uses
    --no-users). The API ships no account deletion (the DPA says accounts are not deleted
    automatically yet, R5, and apps/site/tests/legal-pages.test.mjs fails if the API's code
    deletes from ``app_user``), so the seeder never deletes one."""
    users = sum(len(ws.users) for ws in workspaces)
    return (
        f"kept the seed's {users} sign-in users (dev|<email> at example.com): the API ships no "
        "account deletion; drop the local or CI database to remove them"
    )


def manifest(workspaces: Sequence[Workspace], members: Sequence[str] = ()) -> list[dict[str, Any]]:
    """What k6 reads (``WORKSPACES_FILE``): each workspace's id, tier and who may sign in."""
    return [
        {
            "tenantId": str(ws.tenant_id),
            "tier": ws.tier.name,
            "emails": list(members) or list(ws.users),
        }
        for ws in workspaces
    ]


def _psycopg_url(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://", 1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m cloudoptics.perf.seed",
        description="Seed load-test workspaces with 13 months of cost rows (ADR-028).",
    )
    parser.add_argument("--database-url", required=True, help="where to write (a local DB)")
    parser.add_argument("--allow-host", help="the exact host of a staging-like database")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument(
        "--scale", type=float, help="share of each tier (default 1.0; required with --allow-host)"
    )
    parser.add_argument("--factor", type=int, default=3, help="times expected volume (3)")
    parser.add_argument("--xl", type=int, default=1, help="XL workspaces (3x the largest)")
    parser.add_argument("--today", type=date.fromisoformat, help="default: today (UTC)")
    parser.add_argument("--manifest", type=Path, help="write the k6 workspace list here")
    parser.add_argument("--no-users", action="store_true", help="no dev sign-in users")
    parser.add_argument("--member-email", action="append", default=[], help="existing user")
    parser.add_argument(
        "--max-rows", type=int, help=f"refuse above this (default {MAX_ROWS_DEFAULT:,})"
    )
    parser.add_argument(
        "--jobs", type=int, help="months made at once (default: up to 4 locally, 1 elsewhere)"
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--purge", action="store_true")
    args = parser.parse_args(argv)

    if _environment() == "production":
        raise RefusedError("refusing: this is production (CLOUDOPTICS_ENVIRONMENT)")
    host = check_target(args.database_url, args.allow_host)
    local = args.allow_host is None
    if not local and args.scale is None:
        raise RefusedError(
            "refusing: a seed away from this machine needs --scale (the default 3x plan is about "
            "12.9 GB; RB-24 uses --scale 0.33)"
        )
    scale = 1.0 if args.scale is None else args.scale
    today = args.today or datetime.now(UTC).date()
    workspaces = plan(args.seed, scale=scale, factor=args.factor, xl=args.xl)
    rows = estimated_rows(workspaces, today)
    gib = rows * ROW_BYTES / 2**30
    by_tier: dict[str, int] = {}
    for ws in workspaces:
        by_tier[ws.tier.name] = by_tier.get(ws.tier.name, 0) + 1
    print(f"plan: {len(workspaces)} workspaces {by_tier}, about {rows:,} cost rows, ~{gib:.1f} GiB")
    if args.manifest:
        args.manifest.write_text(
            json.dumps(manifest(workspaces, args.member_email), indent=2) + "\n", encoding="utf-8"
        )
    if args.dry_run:
        return 0
    limit = MAX_ROWS_DEFAULT if args.max_rows is None else args.max_rows
    if rows > limit and not args.purge:
        said = "--max-rows" if args.max_rows is not None else "the default --max-rows"
        raise RefusedError(f"refusing: {rows:,} rows is over {said} {limit:,}")
    jobs = plan_jobs(args.jobs, local=local)

    with connect_checked(args.database_url, args.allow_host) as conn:
        if args.purge:
            print(f"deleted {purge(conn, workspaces)} workspaces")
            if not args.no_users:
                print(kept_users_note(workspaces))
            return 0
        started = datetime.now(UTC)

        def progress(ws: Workspace, n: int) -> None:
            print(f"  {ws.tier.name} {ws.index:04d}: {n:,} rows", flush=True)

        result = seed(
            conn,
            workspaces,
            today,
            users=not args.no_users,
            members=args.member_email,
            progress=progress,
            connect=lambda: connect_checked(args.database_url, args.allow_host),
            jobs=jobs,
        )
    took = (datetime.now(UTC) - started).total_seconds()
    print(
        f"seeded {len(result.seeded)} workspaces ({len(result.skipped)} already there) on "
        f"{host or 'this machine'}, {result.rows:,} cost rows in {took:.0f} s"
    )
    return 0


def cli(argv: list[str] | None = None) -> int:
    """``main`` for a console or a CI log, which may be public: an unexpected error prints its
    type only (a psycopg error carries SQL, parameters and hosts). Refusals are our own words
    and stop the program with them."""
    try:
        return main(argv)
    except SystemExit:
        raise
    except Exception as exc:
        print(f"the seed stopped: {type(exc).__name__} (details withheld)", file=sys.stderr)
        return 1


if __name__ == "__main__":
    logs.install()  # a console or CI log: ids and error types only (platform/logs.py)
    sys.exit(cli())
