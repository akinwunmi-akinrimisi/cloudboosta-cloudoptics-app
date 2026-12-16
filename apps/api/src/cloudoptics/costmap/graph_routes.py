"""Route table edges and subnet types (ADR-023 section 3; helpers of ``graph``).

Subnet types follow the VPC User Guide "Subnet types" definitions (read 16 Dec 2026,
https://docs.aws.amazon.com/vpc/latest/userguide/configure-subnets.html):

- **public**: "a direct route to an internet gateway": an active route to an ``igw-``;
- **isolated**: "no routes to destinations outside its VPC": every active route is ``local``,
  or a gateway endpoint prefix-list route (``DestinationPrefixListId`` to a ``vpce-`` that is a
  collected ``vpce_gateway`` node; an interface or Gateway Load Balancer endpoint is not). Those
  reach an AWS service only, never the internet or another network (stage 2 ambiguity A3;
  bump ``graph.GRAPH_VERSION`` to reverse it);
- **private**: anything else (NAT, transit gateway, peering, virtual private gateway,
  egress-only gateway, instance or interface targets).

A subnet with no explicit association uses its VPC's main route table
(https://docs.aws.amazon.com/vpc/latest/userguide/VPC_Route_Tables.html). Only ``active``
routes count: a ``blackhole`` route is kept in attrs and gives nothing. When
``ec2:DescribeRouteTables`` was not ``ok`` for the Region, or the main table is unknown, the
type is ``None`` ("couldn't check"); it is never guessed.

Pure: no I/O and no AWS calls.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from cloudoptics.costmap.model import MapNodeRecord

DESCRIBE_ROUTE_TABLES = "ec2:DescribeRouteTables"
API = "ec2:DescribeRouteTables#RouteTables"

# Route field -> (node kind it names, how its id looks): the ids the S1 collector keeps.
ROUTE_TARGETS: tuple[tuple[str, str, str], ...] = (
    ("GatewayId", "igw", "igw-"),
    ("GatewayId", "vpce_gateway", "vpce-"),
    ("NatGatewayId", "nat_gateway", "nat-"),
    ("VpcPeeringConnectionId", "vpc_peering", "pcx-"),
    ("EgressOnlyInternetGatewayId", "eigw", "eigw-"),
    ("TransitGatewayId", "tgw_attachment", "tgw-"),
)

# (src, dst, kind, provenance, evidence) and a resolver from native id to node id.
Emit = Callable[[str | None, str | None, str, str, str], None]
Resolve = Callable[[MapNodeRecord, str], str | None]


def _active(route: Mapping[str, Any]) -> bool:
    return route.get("State") == "active"


def _associated(association: Mapping[str, Any]) -> bool:
    state = (association.get("AssociationState") or {}).get("State")
    return state in (None, "associated")


def routes_read(coverage: Mapping[str, Any], region: str | None) -> bool:
    calls = coverage.get("calls") if isinstance(coverage, Mapping) else None
    verdicts = (calls or {}).get(DESCRIBE_ROUTE_TABLES) or {}
    return region is not None and verdicts.get(region) == "ok"


def subnet_type(
    table: MapNodeRecord | None, gateway_endpoint: Callable[[MapNodeRecord, str], bool]
) -> str | None:
    """``gateway_endpoint(table, "vpce-...")``: the id names a collected gateway endpoint. An
    interface or Gateway Load Balancer endpoint (or one not collected) is a way out of the
    VPC, so a prefix-list route to it does not keep the subnet isolated."""
    if table is None:
        return None
    active = [r for r in table.attrs.get("Routes") or [] if _active(r)]
    gateways = [str(r.get("GatewayId") or "") for r in active]
    if any(g.startswith("igw-") for g in gateways):
        return "public"
    for route in active:
        gateway = str(route.get("GatewayId") or "")
        if gateway == "local":
            continue
        if route.get("DestinationPrefixListId") and gateway_endpoint(table, gateway):
            continue
        return "private"
    return "isolated"


class RouteTables:
    """Which table each subnet uses, per (account, Region, VPC)."""

    def __init__(self, nodes: list[MapNodeRecord]) -> None:
        self.tables = [n for n in nodes if n.kind == "route_table"]
        self.main: dict[tuple[str, str | None, str | None], MapNodeRecord] = {}
        self.explicit: dict[tuple[str, str | None, str], tuple[MapNodeRecord, int]] = {}
        for table in self.tables:
            for i, a in enumerate(table.attrs.get("Associations") or []):
                if not _associated(a):
                    continue
                if a.get("Main"):
                    self.main.setdefault((table.account_id, table.region, table.vpc_id), table)
                if a.get("SubnetId"):
                    key = (table.account_id, table.region, str(a["SubnetId"]))
                    self.explicit.setdefault(key, (table, i))

    def for_subnet(self, subnet: MapNodeRecord) -> tuple[MapNodeRecord | None, int | None]:
        """The subnet's table and its association index (None when it is the main table)."""
        found = self.explicit.get((subnet.account_id, subnet.region, subnet.native_id))
        if found is not None:
            return found
        return self.main.get((subnet.account_id, subnet.region, subnet.vpc_id)), None


def route_edges(
    tables: RouteTables,
    subnets: list[MapNodeRecord],
    resolve: Resolve,
    tgw_attachment: Callable[[MapNodeRecord, str], str | None],
    emit: Emit,
    at: str,
) -> None:
    """subnet -> route table (config, or derived for the main table); table -> gateways."""
    for subnet in subnets:
        table, index = tables.for_subnet(subnet)
        if table is None:
            continue
        if index is not None:
            path = f"{API}[{table.native_id}].Associations[{index}].SubnetId"
            emit(subnet.node_id, table.node_id, "routes_to", "config", f"{path}{at}")
        else:
            path = f"derived:main-route-table#{API}[{table.native_id}].Associations[].Main"
            emit(subnet.node_id, table.node_id, "routes_to", "derived", f"{path}{at}")
    for table in tables.tables:
        for i, route in enumerate(table.attrs.get("Routes") or []):
            if not _active(route):
                continue
            for field, kind, prefix in ROUTE_TARGETS:
                target = str(route.get(field) or "")
                if not target.startswith(prefix):
                    continue
                if kind == "tgw_attachment":
                    dst = tgw_attachment(table, target)
                else:
                    dst = resolve(table, target)
                path = f"{API}[{table.native_id}].Routes[{i}].{field}"
                emit(table.node_id, dst, "routes_to", "config", f"{path}{at}")
