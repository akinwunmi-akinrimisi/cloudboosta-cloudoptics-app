"""The application map's routes: turn it on, refresh it, and say what we couldn't see.

ADR-023 sections 9 and 11. Every route goes through ``require_role`` (path workspace checked
against the membership, 404 otherwise; a connect-invite session is not a bearer token, so it is
refused before this module runs). A connection is read under the workspace's row-level security,
so another workspace's connection is a 404 here too.

Coverage answers carry counts and fixed wording only: AWS error text, account ids, ARNs and
node attributes never reach a response (S13).
"""

from __future__ import annotations

import re
import uuid
from collections import Counter
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, status
from sqlalchemy import text

from cloudoptics.audit import log as audit
from cloudoptics.connectors import aws
from cloudoptics.connectors.routes import access_link
from cloudoptics.connectors.service import (
    ConnectionNotFoundError,
    get_connection,
    read_external_id,
    ready_to_read,
)
from cloudoptics.costmap.collectors.account import EXPLORER, OTHER_REGION_BUCKETS
from cloudoptics.costmap.jobs import discover_after_commit
from cloudoptics.fx.shown import ShownMoney
from cloudoptics.identity.deps import AdminAccess, MemberAccess, Session, ViewerAccess
from cloudoptics.inventory.scanner import USABLE
from cloudoptics.platform.api import ApiModel, user_actor
from cloudoptics.platform.settings import get_settings

router = APIRouter(prefix="/v1/tenants/{tenant_id}", tags=["map"])

MAPPED = text(
    "SELECT id FROM cloud_connection WHERE tenant_id = :t AND provider = 'aws' "
    "AND status = ANY(:ok) AND map_access = 'on' ORDER BY created_at, id"
)
AWS_CONNECTIONS = text(
    "SELECT id, map_access, map_checked_at FROM cloud_connection "
    "WHERE tenant_id = :t AND provider = 'aws' AND status <> 'disconnected' "
    "ORDER BY created_at, id"
)
# The newest good snapshot of each connection, else its newest finished one (a failed run
# leaves the earlier map readable, S16). Running snapshots are not shown.
LATEST = text(
    "SELECT DISTINCT ON (connection_id) connection_id, id, status, started_at, finished_at, "
    "regions, node_count, coverage FROM map_snapshot "
    "WHERE tenant_id = :t AND connection_id = ANY(:c) AND status <> 'running' "
    "ORDER BY connection_id, (status IN ('succeeded', 'partial')) DESC, started_at DESC, id DESC"
)
# The newest finished-or-failed run of each connection, good or not: tells the user when the
# map they see is not from the last attempt.
LAST_RUN = text(
    "SELECT DISTINCT ON (connection_id) connection_id, id, status, started_at, finished_at "
    "FROM map_snapshot WHERE tenant_id = :t AND connection_id = ANY(:c) AND status <> 'running' "
    "ORDER BY connection_id, started_at DESC, id DESC"
)
KIND_COUNTS = text(
    "SELECT snapshot_id, kind, count(*) AS n FROM map_node "
    "WHERE tenant_id = :t AND snapshot_id = ANY(:s) GROUP BY snapshot_id, kind"
)

SERVICE_NAMES = {
    "ec2": "EC2",
    "elasticloadbalancing": "Load balancers",
    "ecs": "ECS",
    "eks": "EKS",
    "lambda": "Lambda",
    "rds": "RDS",
    "elasticache": "ElastiCache",
    "dynamodb": "DynamoDB",
    "sqs": "SQS",
    "sns": "SNS",
    "apigateway": "API Gateway",
    "cloudfront": "CloudFront",
    "s3": "S3",
    "route53": "Route 53",
    "cloudformation": "CloudFormation",
    "tag": "Tags",
    "servicecatalog": "AppRegistry",
}
TYPE_NAMES = {
    "states:stateMachine": "Step Functions state machines",
    "lambda:function": "Lambda functions",
    "cloudfront:distribution": "CloudFront distributions",
    "kinesis:stream": "Kinesis streams",
    "secretsmanager:secret": "Secrets Manager secrets",
    "kms:key": "KMS keys",
    "iam:role": "IAM roles",
    "logs:log-group": "CloudWatch log groups",
    "events:rule": "EventBridge rules",
    "ecr:repository": "ECR repositories",
}
SAFE_SERVICE = re.compile(r"^[a-z0-9-]{1,40}$")
# Counts for resource types the map does not draw: only the fixed names above get their own
# line; any other type is counted under one generic line, whatever AWS called it (S13).
OTHER_TYPES = "Other resource types"

# What no connection can show, with how to see more (ADR-023 section 11): (key, item, detail).
FIXED_LINES: tuple[tuple[str, str, str], ...] = (
    ("lambda_vpc", "Lambda VPC placement", "Not read, because these settings can hold secrets."),
    (
        "origins",
        "CloudFront origins and API Gateway integrations",
        "Not read, because these settings can hold secrets.",
    ),
    ("sns", "SNS subscribers", "Not offered, because subscribers can be personal data."),
    (
        "traffic",
        "Actual traffic between resources",
        "Needs VPC Flow Logs, which Cloudoptics does not ask for yet.",
    ),
)


OLDER_STACK = (
    "This AWS account still uses an older CloudOptics stack, which cannot turn on the map. "
    "In Connections, choose Move to the single stack first, then turn on the map."
)


class MapUpdate(ApiModel):
    update_url: str
    # "stack_update": update the access stack in place; "move": create the access stack (map on).
    link: Literal["stack_update", "move"] = "stack_update"
    parameter: Literal["EnableApplicationMap"] = "EnableApplicationMap"
    value: Literal["true"] = "true"


class MapRefresh(ApiModel):
    """``queued``: connections queued for discovery (one already queued counts)."""

    queued: int


# Where a "What we couldn't see" line lets the customer see more. S5b (ADR-024 section 11) adds
# ``cw_limit`` (the monthly CloudWatch read limit) and ``compute_optimizer`` (AWS's opt-in page).
CouldntSeeLink = Literal["map_role", "split_data", "refresh", "cw_limit", "compute_optimizer"]


class CouldntSee(ApiModel):
    """One line of "What we couldn't see". ``key`` names the line (``couldnt_see.KEYS``) and
    never changes with its wording; ``cost_usd`` is an amount the line is about, and
    ``cost_shown`` the same in the reader's currency (``costmap.local``); ``link`` is where the
    customer can let us see more."""

    key: str
    item: str
    detail: str
    cost_usd: Decimal | None = None
    cost_shown: ShownMoney | None = None
    link: CouldntSeeLink | None = None


class LatestSnapshot(ApiModel):
    snapshot_id: uuid.UUID
    status: Literal["succeeded", "partial", "failed"]
    started_at: datetime
    finished_at: datetime | None
    regions: list[str]
    node_count: int
    counts_by_kind: dict[str, int]
    couldnt_see: list[CouldntSee]


class LastRun(ApiModel):
    status: Literal["succeeded", "partial", "failed"]
    started_at: datetime
    finished_at: datetime | None


LAST_RUN_FAILED = "The last check failed, so this shows the previous result."


class ConnectionCoverage(ApiModel):
    connection_id: uuid.UUID
    map_access: Literal["off", "requested", "on", "lost"]
    map_checked_at: datetime | None
    latest: LatestSnapshot | None
    # The newest run that is not still running, even when ``latest`` is an older good one.
    last_run: LastRun | None


def _plural(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


def _service(action: str) -> str | None:
    prefix = action.split(":", 1)[0]
    return prefix if SAFE_SERVICE.match(prefix) else None


def _label(service: str) -> str:
    return SERVICE_NAMES.get(service, service)


def _call_lines(calls: dict[str, Any]) -> list[CouldntSee]:
    """Denied calls by service, then calls that did not finish, then the explorer cross-check.

    Only the service (our own action's prefix) and the verdict are used, never AWS's message.
    """
    denied: set[str] = set()
    unchecked: set[str] = set()
    explorer_off = False
    for action, regions in sorted(calls.items()):
        service = _service(action)
        # The explorer cross-check is judged on its own below, whatever SAFE_SERVICE says of
        # its prefix: "not_available" there means no Resource Explorer index (a line of its
        # own), while for every other service it only means a Region that is not enabled.
        verdicts = set(regions.values()) if isinstance(regions, dict) else set()
        if service is None:
            continue
        if action == EXPLORER:
            explorer_off = "not_available" in verdicts
        if "denied" in verdicts:
            denied.add(service)
        elif verdicts & {"throttled", "error", "not_called"}:
            unchecked.add(service)
    lines = [
        CouldntSee(
            key="denied",
            item=f"{_label(s)} (denied)",
            detail=(
                "The map role allows these reads, but your account denied them (for example "
                "an organisation policy). Allow them for the map role, then refresh."
            ),
        )
        for s in sorted(denied)
    ]
    lines += [
        CouldntSee(
            key="unchecked",
            item=f"{_label(s)} (couldn't check)",
            detail="We could not finish these reads this time. Refresh to try again.",
        )
        for s in sorted(unchecked - denied)
    ]
    if explorer_off:
        lines.append(
            CouldntSee(
                key="explorer",
                item="Resources we don't draw",
                detail=(
                    "We could not count them: AWS Resource Explorer is not set up in this account."
                ),
            )
        )
    return lines


def _account_lines(accounts: dict[str, Any]) -> list[CouldntSee]:
    verdicts = Counter(v for v in accounts.values() if isinstance(v, str))
    lines = []
    if verdicts["no_map_role"]:
        n = verdicts["no_map_role"]
        lines.append(
            CouldntSee(
                key="accounts_no_role",
                item="Accounts without the map role",
                detail=f"{_plural(n, 'account has', 'accounts have')} no map role yet. "
                "Add the map role there: update the Cloudoptics stack in that account, or for "
                "an AWS Organization, update the StackSet from the management account.",
                link="map_role",
            )
        )
    if verdicts["error"]:
        n = verdicts["error"]
        lines.append(
            CouldntSee(
                key="accounts_unreachable",
                item="Accounts we couldn't reach",
                detail=f"{_plural(n, 'account', 'accounts')} did not answer this time. "
                "Refresh to try again.",
            )
        )
    return lines


def _uncovered_lines(uncovered: dict[str, Any]) -> list[CouldntSee]:
    counts = {k: v for k, v in uncovered.items() if isinstance(v, int) and v > 0}
    lines: list[CouldntSee] = []
    other = 0
    for kind, n in sorted(counts.items()):
        if kind == OTHER_REGION_BUCKETS:
            lines.append(
                CouldntSee(
                    key="s3_other_regions",
                    item="S3 buckets in other Regions",
                    detail=f"{n} S3 buckets in Regions we did not scan.",
                )
            )
        elif kind in TYPE_NAMES:
            name = TYPE_NAMES[kind]
            lines.append(
                CouldntSee(key="uncovered", item=name, detail=f"{n} {name} we don't draw yet")
            )
        else:
            other += n
    if other:
        lines.append(
            CouldntSee(
                key="uncovered",
                item=OTHER_TYPES,
                detail=f"{other} other resources we don't draw yet",
            )
        )
    return lines


def coverage_lines(coverage: Mapping[str, Any]) -> list[CouldntSee]:
    """What one snapshot's calls, accounts and uncounted types could not show, from verdict
    codes and counts only (no fixed lines)."""
    calls = coverage.get("calls")
    accounts = coverage.get("accounts")
    uncovered = coverage.get("uncovered")
    return [
        *_call_lines(calls if isinstance(calls, dict) else {}),
        *_account_lines(accounts if isinstance(accounts, dict) else {}),
        *_uncovered_lines(uncovered if isinstance(uncovered, dict) else {}),
    ]


def fixed_line(key: str) -> CouldntSee:
    [(item, detail)] = [(i, d) for k, i, d in FIXED_LINES if k == key]
    return CouldntSee(key=key, item=item, detail=detail)


def couldnt_see(coverage: dict[str, Any]) -> list[CouldntSee]:
    """The ADR section 11 lines for one snapshot (the connection's coverage card)."""
    return [*coverage_lines(coverage), *(fixed_line(k) for k, _, _ in FIXED_LINES)]


@router.post("/connections/{connection_id}/map/enable", response_model=MapUpdate)
async def enable_map(
    connection_id: uuid.UUID, request: Request, access: AdminAccess, session: Session
) -> MapUpdate:
    """Where to set ``EnableApplicationMap`` on the customer's stack. The stack's callback and
    the role check turn the map on; nothing here changes ``map_access``.

    The access stack gets its in-place update page. An older stack gets the move link (the
    access stack, created with the map on), or 409 when quick-create links are off."""
    try:
        row = await get_connection(session, connection_id)
        if row.provider != "aws" or row.tenant_id != access.tenant_id:
            raise ConnectionNotFoundError(connection_id)
        if row.stack_name != aws.ACCESS_STACK_NAME:
            # The move link below carries the External ID: KMS with nothing held (ADR-029 §8),
            # nothing written before, and then the row as it is now (#221 review).
            row = await ready_to_read(session, row, access.tenant_id)
    except ConnectionNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Connection not found") from exc
    settings = get_settings()
    link: Literal["stack_update", "move"]
    if row.stack_name == aws.ACCESS_STACK_NAME:
        url = aws.stack_update_url(settings.cfn_access_template_url, row.stack_name)
        link = "stack_update"
    else:
        # An older stack (the billing-only template) cannot take the map parameter: the move
        # link creates the combined access stack, with the map on, for this same connection.
        moved = access_link(
            settings,
            external_id=await read_external_id(session, row, access.tenant_id, waited=True),
            connection_ref=f"c:{row.id}",
            tenant_id=row.tenant_id,
            enable_map=True,
        )
        if moved is None:
            # Quick-create links are off, so no link can create the access stack with the map
            # on. Updating the older stack in place with the access template is not the move
            # (it would replace that stack's roles and need values typed by hand): send the
            # admin to the move steps instead. Nothing was handed out, so nothing is audited.
            raise HTTPException(status.HTTP_409_CONFLICT, OLDER_STACK)
        url, link = moved, "move"
    # Written once the link is known, so the row says which link the admin was given (never
    # the link itself: it carries the external id).
    await audit.record(
        session,
        tenant_id=access.tenant_id,
        actor=user_actor(request, access.user.id),
        action="connection.map_requested",
        target_type="cloud_connection",
        target_id=str(connection_id),
        after={"parameter": "EnableApplicationMap", "value": "true", "link": link},
    )
    return MapUpdate(update_url=url, link=link)


@router.post("/map/refresh", response_model=MapRefresh)
async def refresh_map(request: Request, access: MemberAccess, session: Session) -> MapRefresh:
    """Queue discovery for every AWS connection with the map on, once this request has committed.

    ``discover_after_commit`` runs the discovery inline or queues it (``start_discover``), and
    the queue's per-connection lock keeps a second refresh from adding a second job. A
    connection with the map off is skipped. ``queued`` counts connections queued for
    discovery, including one whose job was already queued.
    """
    rows = (await session.execute(MAPPED, {"t": access.tenant_id, "ok": list(USABLE)})).all()
    for row in rows:
        discover_after_commit(session, access.tenant_id, row.id)
    await audit.record(
        session,
        tenant_id=access.tenant_id,
        actor=user_actor(request, access.user.id),
        action="map.refresh_requested",
        target_type="tenant",
        target_id=str(access.tenant_id),
        after={"connections": len(rows)},
    )
    return MapRefresh(queued=len(rows))


@router.get("/map/coverage", response_model=list[ConnectionCoverage])
async def map_coverage(access: ViewerAccess, session: Session) -> list[ConnectionCoverage]:
    """Per AWS connection: the map's state and what its newest snapshot could not see."""
    t = access.tenant_id
    connections = (await session.execute(AWS_CONNECTIONS, {"t": t})).all()
    ids = [c.id for c in connections]
    latest = {r.connection_id: r for r in (await session.execute(LATEST, {"t": t, "c": ids})).all()}
    last = {r.connection_id: r for r in (await session.execute(LAST_RUN, {"t": t, "c": ids})).all()}
    counts: dict[uuid.UUID, dict[str, int]] = {}
    snapshot_ids = [r.id for r in latest.values()]
    for r in (await session.execute(KIND_COUNTS, {"t": t, "s": snapshot_ids})).all():
        counts.setdefault(r.snapshot_id, {})[r.kind] = r.n
    return [
        ConnectionCoverage(
            connection_id=c.id,
            map_access=c.map_access,
            map_checked_at=c.map_checked_at,
            latest=_latest(latest[c.id], counts, last.get(c.id)) if c.id in latest else None,
            last_run=LastRun.model_validate(last[c.id]) if c.id in last else None,
        )
        for c in connections
    ]


def _latest(row: Any, counts: dict[uuid.UUID, dict[str, int]], last: Any) -> LatestSnapshot:
    lines = couldnt_see(row.coverage if isinstance(row.coverage, dict) else {})
    if last is not None and last.id != row.id and last.status == "failed":
        lines.insert(0, CouldntSee(key="last_check", item="Last check", detail=LAST_RUN_FAILED))
    return LatestSnapshot(
        snapshot_id=row.id,
        status=row.status,
        started_at=row.started_at,
        finished_at=row.finished_at,
        regions=list(row.regions),
        node_count=row.node_count,
        counts_by_kind=dict(sorted(counts.get(row.id, {}).items())),
        couldnt_see=lines,
    )
