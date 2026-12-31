"""Daily discovery of a connection's architecture into an immutable snapshot (ADR-023 section 4).

For each account of the connection: assume the map role, list the enabled Regions, keep those
with cost in the last 35 days plus us-east-1, run the per-Region collectors four Regions at a
time, then the account-wide collector once. The snapshot is written as ``running`` first, then
its nodes, then its verdict; readers use the newest ``succeeded`` or ``partial`` snapshot, so a
run that fails or never finishes never replaces a good map.

boto3 sessions are not thread-safe and clients are (S6): every client is built from the
tenant's own assumed session in one thread, then handed to the worker threads, and dropped at
the end of the run. Logs carry ids, Regions, actions, verdicts and counts only (S13).
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from cloudoptics.connectors.accounts import scan_account_ids
from cloudoptics.connectors.aws import about_us, map_role_arn, session_name
from cloudoptics.connectors.crypto import get_encryptor
from cloudoptics.connectors.service import get_connection, get_session_factory
from cloudoptics.connectors.validation import Check
from cloudoptics.costmap import build, snapshots
from cloudoptics.costmap.access import CHECK_ID, CHECK_LABEL, DENIED_CODES, apply_map_check
from cloudoptics.costmap.collectors import account, compute, data, network
from cloudoptics.costmap.model import (
    Collected,
    Coverage,
    MapNodeRecord,
    function_arn,
    node_id,
    single,
)
from cloudoptics.inventory.scanner import USABLE
from cloudoptics.platform.db import get_sessionmaker, scope

log = logging.getLogger(__name__)

# s2.0: tag-only Lambda and CloudFront nodes (stage 2); s3.0: ENI Status kept (stage 3).
COLLECTOR_VERSION = "s3.0"
DISCOVERY_DEADLINE_S = 900  # a whole discovery; Regions not started by then are "error" (S16)
REGION_CONCURRENCY = 4  # Regions per account at once (S7)
HOME_REGION = "us-east-1"
COST_DAYS = 35
GLOBAL = "global"  # the coverage key of account-wide calls
DESCRIBE_REGIONS = "ec2:DescribeRegions"
FAILING: frozenset[str] = frozenset({"denied", "throttled", "error"})

# Per-Region clients, by the boto3 service name the collectors also use as the key.
REGIONAL_SERVICES = (
    "ec2",
    "elbv2",
    "ecs",
    "eks",
    "lambda",
    "rds",
    "elasticache",
    "dynamodb",
    "sqs",
    "sns",
    "apigateway",
    "apigatewayv2",
)
ACCOUNT_REGIONAL_CLIENTS = {
    "s3_by_region": "s3",
    "cloudformation_by_region": "cloudformation",
    "tagging_by_region": "resourcegroupstaggingapi",
    "appregistry_by_region": "servicecatalog-appregistry",
}
ACCOUNT_GLOBAL_CLIENTS = {
    "s3": "s3",
    "route53": "route53",
    "resource_explorer": "resource-explorer-2",
}

DiscoveryStatus = Literal["skipped", "succeeded", "partial", "failed"]
AccountAccess = Literal["ok", "no_map_role", "error"]

#: ``:since`` is a UTC day from Python, as ``usage_date`` is (the bill's UTC charge day);
#: ``current_date`` would be the database session's date.
COSTED_REGIONS = text(
    "SELECT DISTINCT region_id FROM cost_daily WHERE connection_id = :c "
    "AND region_id IS NOT NULL AND usage_date >= :since"
)


@dataclass
class Run:
    """What one discovery found, across accounts."""

    nodes: list[MapNodeRecord] = field(default_factory=list)
    accounts: dict[str, AccountAccess] = field(default_factory=dict)
    by_region: dict[str, Collected] = field(default_factory=dict)  # verdicts per Region key
    uncovered: dict[str, int] = field(default_factory=dict)
    regions: set[str] = field(default_factory=set)
    map_lost: bool = False

    def record(self, region: str, collected: Collected) -> None:
        target = self.by_region.setdefault(region, Collected())
        for action, coverage in collected.calls.items():
            target.record(action, coverage)

    def calls(self) -> dict[str, dict[str, Coverage]]:
        out: dict[str, dict[str, Coverage]] = {}
        for region in sorted(self.by_region):
            for action, coverage in self.by_region[region].calls.items():
                out.setdefault(action, {})[region] = coverage
        return dict(sorted(out.items()))

    def status(self) -> DiscoveryStatus:
        if not any(a == "ok" for a in self.accounts.values()):
            return "failed"
        if any(a != "ok" for a in self.accounts.values()):
            return "partial"
        failing = any(
            c in FAILING for collected in self.by_region.values() for c in collected.calls.values()
        )
        return "partial" if failing else "succeeded"


async def regions_to_scan(
    session: AsyncSession, connection_id: uuid.UUID, enabled: Sequence[str]
) -> list[str]:
    """Regions with cost in the last 35 days, plus us-east-1, kept only if enabled, sorted."""
    since = datetime.now(UTC).date() - timedelta(days=COST_DAYS)
    rows = await session.execute(COSTED_REGIONS, {"c": connection_id, "since": since})
    wanted = {str(r[0]) for r in rows} | {HOME_REGION}
    return sorted(r for r in set(enabled) if r in wanted)


def _unstarted() -> Collected:
    """Every action the per-Region collectors make, as "error": the Region never ran."""
    out = Collected()
    for op in (*network.MAX_RESULTS, "DescribeAvailabilityZones", "DescribeAddresses"):
        out.record(f"ec2:{op}", "error")
    for skipped in (
        compute.collect({}, account_id="", region=""),
        data.collect({}, account_id="", region=""),
    ):
        for action in skipped.calls:
            out.record(action, "error")
    return out


def _account_unstarted(regions: Sequence[str]) -> Collected:
    out = Collected()
    for action in account.collect({}, account_id="", regions=regions or [HOME_REGION]).calls:
        out.record(action, "error")
    return out


def _assume(factory: Any, external_id: str, tenant_id: uuid.UUID, account_id: str) -> Any:
    return factory.assume(map_role_arn(account_id), external_id, session_name(tenant_id, "map"))


def _enabled_regions(aws: Any) -> tuple[list[str], Collected]:
    probe = Collected()
    ec2 = aws.client("ec2", HOME_REGION)
    resp = single(probe, DESCRIBE_REGIONS, ec2.describe_regions)
    names = [r["RegionName"] for r in (resp or {}).get("Regions", []) if r.get("RegionName")]
    return names, probe


def _collect_account(
    aws: Any, account_id: str, regions: list[str], deadline: float
) -> tuple[dict[str, Collected], account.AccountCollected | None]:
    """Run the collectors for one account (blocking: called through run_in_threadpool).

    Clients are built here, in the calling thread, before any worker thread starts (S6).
    """
    regional = {
        r: {service: aws.client(service, r) for service in REGIONAL_SERVICES} for r in regions
    }
    clients: dict[str, Any] = {
        key: aws.client(service, HOME_REGION) for key, service in ACCOUNT_GLOBAL_CLIENTS.items()
    }
    for key, service in ACCOUNT_REGIONAL_CLIENTS.items():
        clients[key] = {r: aws.client(service, r) for r in regions}

    def one(region: str) -> tuple[str, Collected | None]:
        if time.monotonic() >= deadline:
            log.warning("costmap account %s region %s: not started (deadline)", account_id, region)
            return region, None
        ready = regional[region]
        try:
            out = network.collect(ready["ec2"], account_id=account_id, region=region)
            out.extend(compute.collect(ready, account_id=account_id, region=region))
            out.extend(data.collect(ready, account_id=account_id, region=region))
        except Exception as exc:  # a malformed answer must not sink the other Regions
            log.warning(
                "costmap account %s region %s: collector failed (%s)",
                account_id,
                region,
                type(exc).__name__,
            )
            return region, None
        return region, out

    with ThreadPoolExecutor(max_workers=REGION_CONCURRENCY) as pool:
        results = dict(pool.map(one, regions))
    per_region = {r: c if c is not None else _unstarted() for r, c in results.items()}
    if time.monotonic() >= deadline:
        return per_region, None
    try:
        whole = account.collect(clients, account_id=account_id, regions=regions)
    except Exception as exc:
        log.warning(
            "costmap account %s: account collector failed (%s)", account_id, type(exc).__name__
        )
        return per_region, None
    return per_region, whole


def _arn_kind(arn: str) -> str | None:
    """``lambda`` for a function ARN, ``cloudfront`` for a distribution ARN, else None."""
    parts = arn.split(":")
    if len(parts) < 6 or parts[0] != "arn":
        return None
    if parts[2] == "lambda" and parts[5] == "function" and len(parts) >= 7 and parts[6]:
        return "lambda"
    if parts[2] == "cloudfront" and parts[5].startswith("distribution/"):
        return "cloudfront"
    return None


def _function_targets(node: MapNodeRecord) -> list[str]:
    """Function ARNs an event source mapping invokes or a target group sends to."""
    if node.kind == "event_source_mapping":
        found = node.attrs.get("FunctionArn")
        return [found] if isinstance(found, str) else []
    if node.kind == "target_group":
        return [
            t["Id"]
            for t in node.attrs.get("Targets") or []
            if isinstance(t, dict) and isinstance(t.get("Id"), str)
        ]
    return []


def _unlisted_nodes(
    whole: account.AccountCollected, nodes: list[MapNodeRecord]
) -> list[MapNodeRecord]:
    """Lambda functions and CloudFront distributions that no collector lists (stage 2).

    No Lambda or CloudFront API is called (ADR-023 Q2 = no): a function is known from the
    tagging API, an event source mapping's ``FunctionArn`` or a target group's Lambda target,
    in that order (``seenVia``); a distribution from the tagging API only. Qualified function
    ARNs (``:alias``, ``:version``) become the function. Any other tag-only ARN is not a node:
    Resource Explorer already counts it under ``uncovered``.
    """
    known = {n.arn for n in nodes if n.arn} | {n.native_id for n in nodes}
    seen: dict[str, str] = {}
    tags: dict[str, dict[str, str]] = {}
    sources = [(arn, "tagging") for arn in sorted(whole.tags_by_arn)]
    for node in sorted(nodes, key=lambda n: n.node_id):
        via = "event_source_mapping" if node.kind == "event_source_mapping" else "target_group"
        sources += [(arn, via) for arn in _function_targets(node)]
    for raw, via in sources:
        kind = _arn_kind(raw)
        if kind is None:
            continue
        arn = function_arn(raw) if kind == "lambda" else raw
        if arn in known:
            continue
        seen.setdefault(arn, via)
        if via == "tagging":
            tags[arn] = {**tags.get(arn, {}), **whole.tags_by_arn[raw]}
    out: list[MapNodeRecord] = []
    for arn in sorted(seen):
        parts = arn.split(":")
        if _arn_kind(arn) == "lambda":
            region: str | None = parts[3]
            kind, name = "lambda", parts[6]
            stack = whole.stack_of.get(arn) or whole.stack_of.get((parts[3], name))
        else:
            region, kind, name = None, "cloudfront", parts[5].split("/", 1)[1]
            stack = whole.stack_of.get(arn)
        out.append(
            MapNodeRecord(
                node_id=node_id(parts[4], region, arn),
                kind=kind,
                native_id=arn,
                account_id=parts[4],
                region=region,
                arn=arn,
                name=name,
                tags=dict(sorted(tags.get(arn, {}).items())),
                cfn_stack=stack,
                attrs={"seenVia": seen[arn]},
            )
        )
    return out


def _merge_account(run: Run, whole: account.AccountCollected, nodes: list[MapNodeRecord]) -> None:
    """Tagging API tags (the collector's own tags win) and the CloudFormation stack, plus the
    Lambda and CloudFront nodes only tags, event sources and target groups name."""
    nodes = [*nodes, *_unlisted_nodes(whole, nodes)]
    for node in nodes:
        tags = node.tags
        if node.arn and node.arn in whole.tags_by_arn:
            tags = {**whole.tags_by_arn[node.arn], **node.tags}
        stack = node.cfn_stack
        if stack is None:
            if node.arn:
                stack = whole.stack_of.get(node.arn)
            if stack is None and node.native_id.startswith("arn:"):
                stack = whole.stack_of.get(node.native_id)
            if stack is None and node.region:
                stack = whole.stack_of.get((node.region, node.native_id))
        run.nodes.append(replace(node, tags=tags, cfn_stack=stack))


async def _discover_account(
    run: Run,
    factory: Any,
    external_id: str,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    account_id: str,
    own: bool,
    deadline: float,
) -> None:
    try:
        aws = await run_in_threadpool(_assume, factory, external_id, tenant_id, account_id)
    except (ClientError, BotoCoreError) as exc:
        code = (
            str(exc.response.get("Error", {}).get("Code", "ClientError"))
            if isinstance(exc, ClientError)
            else type(exc).__name__
        )
        # Only a definite denial means the role is gone; anything else is "couldn't check",
        # as is a denial about our own credentials (``aws.about_us``, #221 review).
        denied = isinstance(exc, ClientError) and code in DENIED_CODES and not about_us(exc)
        run.accounts[account_id] = "no_map_role" if denied else "error"
        run.map_lost = run.map_lost or (denied and own)
        log.warning(
            "costmap connection %s account %s: assume failed (%s)", connection_id, account_id, code
        )
        return
    run.accounts[account_id] = "ok"
    enabled, probe = await run_in_threadpool(_enabled_regions, aws)
    run.record(HOME_REGION, probe)
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        regions = await regions_to_scan(session, connection_id, enabled)
    run.regions.update(regions)
    per_region, whole = await run_in_threadpool(
        _collect_account, aws, account_id, regions, deadline
    )
    nodes: list[MapNodeRecord] = []
    for region, collected in per_region.items():
        nodes.extend(collected.nodes)
        run.record(region, collected)
    if whole is None:
        run.record(GLOBAL, _account_unstarted(regions))
        run.nodes.extend(nodes)
        return
    nodes.extend(whole.nodes)
    run.record(GLOBAL, whole)  # the worst verdict per action across Regions, as given
    for kind, count in whole.uncovered.items():
        run.uncovered[kind] = run.uncovered.get(kind, 0) + count
    _merge_account(run, whole, nodes)


async def _store(
    tenant_id: uuid.UUID, connection_id: uuid.UUID, snapshot_id: uuid.UUID, run: Run
) -> DiscoveryStatus:
    unique: dict[str, MapNodeRecord] = {}
    for node in run.nodes:
        unique.setdefault(node.node_id, node)
    status = run.status()
    await snapshots.finish(
        tenant_id,
        connection_id,
        snapshot_id,
        nodes=list(unique.values()),
        status=status,
        regions=sorted(run.regions),
        coverage={"accounts": run.accounts, "calls": run.calls(), "uncovered": run.uncovered},
    )
    log.info(
        "costmap connection %s: %s, %d nodes, %d accounts, %d regions",
        connection_id,
        status,
        len(unique),
        len(run.accounts),
        len(run.regions),
    )
    return status


async def discover_connection(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> DiscoveryStatus:
    """Discover one connection's architecture into a new snapshot."""
    deadline = time.monotonic() + DISCOVERY_DEADLINE_S
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        # A run that is still "running" past the deadline died with its worker (S8, S16). The
        # job may run up to 1800 s (TASK_TIMEOUTS), past this 900 s, but a live run is never
        # caught here: every queued run holds the Procrastinate lock costmap:<connection>, so
        # two discoveries of one connection never run at once. Inline mode has no lock; there
        # a still-running run marked failed keeps "failed" (FINISH_SNAPSHOT needs "running").
        await snapshots.mark_interrupted(session, connection_id, DISCOVERY_DEADLINE_S)
        conn = await get_connection(session, connection_id)
        if conn.provider != "aws" or conn.status not in USABLE or conn.map_access != "on":
            return "skipped"
        accounts = await scan_account_ids(session, connection_id)
        snapshot_id = await snapshots.start(session, tenant_id, connection_id, COLLECTOR_VERSION)
    external_id = get_encryptor().decrypt(bytes(conn.external_id_enc), tenant_id)
    factory = get_session_factory()
    own = str(conn.aws_account_id).strip()
    run = Run()
    try:
        for account_id in accounts:
            await _discover_account(
                run,
                factory,
                external_id,
                tenant_id,
                connection_id,
                account_id,
                account_id == own,
                deadline,
            )
        if run.map_lost:
            lost = Check(CHECK_ID, CHECK_LABEL, "error", "The map role could not be assumed.")
            async with get_sessionmaker()() as session, session.begin():
                await scope(session, tenant_id=tenant_id)
                # Compare-and-set from "on", with its audit row (costmap.access).
                await apply_map_check(session, connection_id, lost, "on")
        status = await _store(tenant_id, connection_id, snapshot_id, run)
    except BaseException:
        await snapshots.fail(tenant_id, snapshot_id)  # cancelled (job deadline) or a bug
        raise
    if status in ("succeeded", "partial"):
        await _start_build(tenant_id, connection_id, snapshot_id)
    return status


async def _start_build(
    tenant_id: uuid.UUID, connection_id: uuid.UUID, snapshot_id: uuid.UUID
) -> None:
    """Build the stored snapshot (stage 2). A failure never changes the snapshot's status: the
    S1 screens still read it, and the hourly sweep builds it again."""
    try:
        await build.start_build(tenant_id, connection_id, snapshot_id)
    except Exception as exc:  # ids and the error type only (S13)
        log.warning(
            "costmap build of snapshot %s (connection %s) not done (%s)",
            snapshot_id,
            connection_id,
            type(exc).__name__,
        )
