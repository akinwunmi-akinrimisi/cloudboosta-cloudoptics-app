"""One "What we couldn't see" list for every application map (ADR-023 section 11, AC7).

``for_application`` builds the lines the review screen and the diagram show for one
application: what the snapshot's calls could not read (``routes.coverage_lines``), what no
connection can show (the fixed lines, only for kinds the application has), what the bill holds
that the map can't place, and what the drawing leaves out. "Actual traffic between resources"
is always there, so the list is never empty.

``cost_facts`` reads a costed snapshot's connection-level figures with the cost routes' own SQL,
and the application's NAT gateways without AWS split data with one narrow query (never the costs
route's full lines, so the review screen stays cheap to load).
Amounts travel in ``cost_usd`` and never inside the text, so the screens show them in the
viewer's currency (PRD CUR AC4). Pure apart from ``cost_facts``; no AWS call.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.costmap import split_data
from cloudoptics.costmap.deploy_couldnt_see import DeployFacts, deploy_lines
from cloudoptics.costmap.local import Local
from cloudoptics.costmap.routes import CouldntSee, coverage_lines, fixed_line
from cloudoptics.fx.shown import ShownMoney

Key = Literal[
    "denied",
    "unchecked",
    "explorer",
    "accounts_no_role",
    "accounts_unreachable",
    "uncovered",
    "s3_other_regions",
    "lambda_vpc",
    "origins",
    "sns",
    "traffic",
    "subnets_unknown",
    "costed_not_discovered",
    "containers",
    "nat_estimate",
    "data_transfer",
    "possible_uses",
    "not_drawn",
    "last_check",
    # Deployment advice (S5b, ADR-024 section 11; deploy_couldnt_see.ORDER).
    "scaling_settings",
    "profiles_paused",
    "workloads_over_limit",
    "ecs_schedules",
    "lmi_limits",
    "startup_time",
    "lambda_config",
    "k8s_autoscalers",
    "memory_use",
    "request_limits",
    "compute_optimizer",
    "replaceable",
]
KEYS: frozenset[str] = frozenset(Key.__args__)  # type: ignore[attr-defined]

CONTAINER_KINDS = frozenset({"ecs_service", "eks_cluster"})
ORIGIN_KINDS = frozenset({"cloudfront", "apigw_rest", "apigw_http"})

# The application's NAT gateways whose traffic split is our estimate: no AWS split cost on them
# (as ``cost_routes.nat_estimates`` over the costs route's lines, in the same order).
NAT_ESTIMATES = text(
    "SELECT n.name, n.native_id FROM map_membership m JOIN map_node n "
    "ON n.snapshot_id = m.snapshot_id AND n.node_id = m.node_id WHERE m.snapshot_id = :s "
    "AND m.group_id = :g AND n.kind = 'nat_gateway' AND NOT EXISTS (SELECT 1 FROM map_cost c "
    "WHERE c.snapshot_id = m.snapshot_id AND c.node_id = m.node_id AND c.bucket = 'node' "
    "AND c.source = 'aws_split') ORDER BY (m.role <> 'member'), m.node_id"
)

SUBNETS_UNKNOWN = CouldntSee(
    key="subnets_unknown",
    item="Subnet types",
    detail="Couldn't check, because we could not read your route tables.",
)


@dataclass(frozen=True)
class CostFacts:
    costed: bool
    days: int
    not_discovered_count: int
    not_discovered_usd: Decimal
    data_transfer_not_tied_usd: Decimal
    split_state: Literal["off", "waiting", "on", "unknown"]
    nat_estimates: tuple[str, ...]  # NAT names whose split is our estimate
    # The two amounts in the reader's currency (``costmap.local``); None in a test's facts.
    not_discovered_shown: ShownMoney | None = None
    data_transfer_not_tied_shown: ShownMoney | None = None


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _cost_lines(costs: CostFacts, kinds: Collection[str]) -> list[CouldntSee]:
    lines: list[CouldntSee] = []
    if costs.not_discovered_count:
        lines.append(
            CouldntSee(
                key="costed_not_discovered",
                item="Costed resources not found on the map",
                detail=(
                    f"{_plural(costs.not_discovered_count, 'resource', 'resources')} in the last "
                    f"{costs.days} days; usually a Region or service we don't scan. This is for "
                    "the whole account, not only this application."
                ),
                cost_usd=costs.not_discovered_usd,
                cost_shown=costs.not_discovered_shown,
            )
        )
    if CONTAINER_KINDS & set(kinds) and costs.split_state != "on":
        lines.append(
            CouldntSee(
                key="containers",
                item="Container cost per service",
                detail=(
                    "Couldn't split, because split cost data is off. Turn it on to see each "
                    "service's share."
                ),
                link="split_data",
            )
        )
    lines += [
        CouldntSee(
            key="nat_estimate",
            item="NAT gateway traffic split is an estimate",
            detail=f"{name}: no AWS cost allocation policy, so its traffic is split by estimate.",
        )
        for name in costs.nat_estimates
    ]
    if costs.data_transfer_not_tied_usd:
        lines.append(
            CouldntSee(
                key="data_transfer",
                item="Data transfer not tied to a resource",
                detail="Across this account, shown as a total, not shared out.",
                cost_usd=costs.data_transfer_not_tied_usd,
                cost_shown=costs.data_transfer_not_tied_shown,
            )
        )
    return lines


def for_application(
    coverage: Mapping[str, Any],
    *,
    kinds: Collection[str],
    subnets_unknown: bool,
    possible_uses: int,
    not_drawn: int,
    costs: CostFacts | None,
    deploy: DeployFacts | None = None,
) -> list[CouldntSee]:
    """The lines, in the ADR section 11 order. ``kinds``: the node kinds in the application;
    ``costs``: None before the connection is costed (then no cost lines); ``deploy``: the
    deployment advice facts (ADR-024 section 11), None while deployment advice is off for the
    workspace, which leaves the list exactly as it was."""
    present = set(kinds)
    lines = coverage_lines(coverage)
    if subnets_unknown:
        lines.append(SUBNETS_UNKNOWN)
    if "lambda" in present:
        lines.append(fixed_line("lambda_vpc"))
    if ORIGIN_KINDS & present:
        lines.append(fixed_line("origins"))
    if "sns_topic" in present:
        lines.append(fixed_line("sns"))
    lines.append(fixed_line("traffic"))
    if costs is not None:
        lines += _cost_lines(costs, present)
    if possible_uses > 0:
        lines.append(
            CouldntSee(
                key="possible_uses",
                item="Possible uses not counted",
                detail=(
                    f"{_plural(possible_uses, 'possible use', 'possible uses')} (a security group "
                    "that only admits itself) not counted in any cost."
                ),
            )
        )
    if not_drawn > 0:
        lines.append(
            CouldntSee(
                key="not_drawn",
                item="Resources not drawn",
                detail=(
                    f"{_plural(not_drawn, 'resource is', 'resources are')} not drawn (target "
                    "groups, Auto Scaling groups, or too many to draw). Their cost is in "
                    '"Other resources in this application".'
                ),
            )
        )
    if deploy is not None:
        lines += deploy_lines(deploy)
    return lines


async def cost_facts(
    session: AsyncSession,
    snapshot_id: uuid.UUID | None,
    connection_id: uuid.UUID,
    group_id: uuid.UUID,
    *,
    tenant_id: uuid.UUID,
    ledger: Local | None = None,
) -> CostFacts | None:
    """Facts from the connection's costed snapshot ``snapshot_id`` (None: not costed, so no
    facts). ``ledger``: the snapshot's amounts in the reader's currency, read when not given."""
    if snapshot_id is None:
        return None
    # Imported here: cost_routes imports group_routes, which imports this module.
    from cloudoptics.costmap import cost_routes, group_routes

    row = (await session.execute(cost_routes.COSTED, {"s": snapshot_id})).one()
    if ledger is None:
        ledger = await cost_routes.ledger_for(session, tenant_id, connection_id, row)
    period = cost_routes._period(row)
    count, not_discovered = 0, Decimal(0)
    for r in await session.execute(cost_routes.NOT_DISCOVERED_BY_SERVICE, {"s": snapshot_id}):
        count += int(r.n)
        not_discovered += Decimal(str(r.cost))
    dt = sum(
        (
            Decimal(str(r.cost))
            for r in await session.execute(cost_routes.DT_NOT_TIED, {"s": snapshot_id})
        ),
        Decimal(0),
    )
    nats = await session.execute(NAT_ESTIMATES, {"s": snapshot_id, "g": group_id})
    split = await split_data.status(session, connection_id)
    return CostFacts(
        costed=True,
        days=period.days if period is not None else 0,
        not_discovered_count=count,
        not_discovered_usd=cost_routes._usd(not_discovered),
        data_transfer_not_tied_usd=cost_routes._usd(dt),
        split_state=split.state,
        nat_estimates=tuple(n.name or group_routes.short_id(n.native_id) for n in nats),
        not_discovered_shown=ledger.shown(
            sum(ledger.summed("costed_not_discovered", lambda r: 0).values(), Decimal(0))
        ),
        data_transfer_not_tied_shown=ledger.shown(
            sum(ledger.summed("region_unattributed", lambda r: 0).values(), Decimal(0))
        ),
    )
