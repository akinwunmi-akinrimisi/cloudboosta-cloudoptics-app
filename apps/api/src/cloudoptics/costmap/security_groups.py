"""Security group edges and inferred data-store links (ADR-023 section 3; graph helper).

- ``allowed`` (config): security group A to B when an **ingress** rule of B names A
  (``ReferencedGroupInfo.GroupId``). It says traffic is permitted, never that it flows. It is
  stored between the groups; stage 4 draws it only inside one application.
- ``uses`` (inferred): a resource to a data store when the resource has group A, the data
  store has group B, and an ingress rule of B names A. Sources: EC2 instances, ECS services
  (awsvpc), EKS clusters and load balancers. Data stores: RDS instances and clusters, and
  ElastiCache. Confidence:

  - ``medium`` when the rule's port range covers the engine's documented **default port**, or
    the rule allows all traffic (``IpProtocol = -1``);
  - ``low`` when the reference exists on another port. S1 does not keep the RDS ``Endpoint``,
    so a custom port is unknown (stage 2 ambiguity A5).

  Rules that name only a CIDR or a prefix list, and egress rules, give no edge.

Default ports, read 16 Dec 2026: RDS ``CreateDBInstance`` ``Port``
(https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_CreateDBInstance.html) and
ElastiCache ``CreateCacheCluster`` ``Port``
(https://docs.aws.amazon.com/AmazonElastiCache/latest/APIReference/API_CreateCacheCluster.html).

Pure: no I/O and no AWS calls.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from cloudoptics.costmap.model import MapNodeRecord

if TYPE_CHECKING:
    from cloudoptics.costmap.graph import Edge

# Engine name prefix -> default port. Longest prefix first, so "aurora-postgresql" is not
# read as "aurora" (Aurora MySQL's legacy engine name).
DEFAULT_PORTS: tuple[tuple[str, int], ...] = (
    ("aurora-postgresql", 5432),
    ("aurora-mysql", 3306),
    ("aurora", 3306),
    ("postgres", 5432),
    ("mysql", 3306),
    ("mariadb", 3306),
    ("oracle", 1521),
    ("sqlserver", 1433),
    ("db2", 50000),
    ("redis", 6379),
    ("valkey", 6379),
    ("memcached", 11211),
)
DATA_STORES = {
    "rds_instance": "VpcSecurityGroupIds",
    "rds_cluster": "VpcSecurityGroupIds",
    "elasticache": "SecurityGroupIds",
}
RULES_API = "ec2:DescribeSecurityGroupRules#SecurityGroupRules"
_CONFIDENCE = {"medium": 0, "low": 1}

# graph imports this module; Edge is imported inside edges() so the import stays one-way.
Key = tuple[str, str | None, str]


def default_port(engine: str) -> int | None:
    engine = engine.lower()
    for prefix, port in DEFAULT_PORTS:
        if engine.startswith(prefix):
            return port
    return None


def _ids(value: Any) -> list[str]:
    return [str(v) for v in value or [] if isinstance(v, str)] if isinstance(value, list) else []


def source_groups(node: MapNodeRecord) -> list[str]:
    """The security groups a resource sends from."""
    a = node.attrs
    match node.kind:
        case "ec2_instance":
            return _ids(a.get("SecurityGroupIds"))
        case "ecs_service":
            vpc = (a.get("networkConfiguration") or {}).get("awsvpcConfiguration") or {}
            return _ids(vpc.get("securityGroups"))
        case "eks_cluster":
            return _ids((a.get("resourcesVpcConfig") or {}).get("securityGroupIds"))
        case "alb" | "nlb":
            return _ids(a.get("SecurityGroups"))
    return []


def _covers(rule: Mapping[str, Any], port: int | None) -> str | None:
    """``all-traffic`` or ``default-port`` when the rule admits the port; else None."""
    proto = str(rule.get("IpProtocol", ""))
    if proto == "-1":
        return "all-traffic"
    if port is None or proto not in ("tcp", "6"):
        return None
    low, high = rule.get("FromPort"), rule.get("ToPort")
    if isinstance(low, int) and isinstance(high, int) and low <= port <= high:
        return "default-port"
    return None


def _ingress_refs(group: MapNodeRecord) -> Iterator[tuple[int, Mapping[str, Any], str]]:
    for i, rule in enumerate(group.attrs.get("Rules") or []):
        if not isinstance(rule, Mapping) or rule.get("IsEgress"):
            continue
        ref = rule.get("ReferencedGroupId")
        if isinstance(ref, str) and ref:
            yield i, rule, ref


def edges(nodes: Sequence[MapNodeRecord], snapshot_id: str) -> list[Edge]:
    """``allowed`` and ``uses`` edges, deterministic for any order of ``nodes``."""
    from cloudoptics.costmap.graph import Edge

    at = f"@{snapshot_id}"
    ordered = sorted(nodes, key=lambda n: n.node_id)
    groups: dict[Key, MapNodeRecord] = {
        (g.account_id, g.region, g.native_id): g for g in ordered if g.kind == "security_group"
    }
    senders: dict[Key, list[MapNodeRecord]] = {}
    for n in ordered:
        for sg in source_groups(n):
            senders.setdefault((n.account_id, n.region, sg), []).append(n)
    out: list[Edge] = []
    for (account_id, region, gid), group in sorted(groups.items(), key=lambda kv: kv[1].node_id):
        for i, _, ref in _ingress_refs(group):
            source = groups.get((account_id, region, ref))
            if source is not None:
                path = f"{RULES_API}[{gid}:{i}].ReferencedGroupInfo.GroupId{at}"
                out.append(Edge(source.node_id, group.node_id, "allowed", "config", path))
    best: dict[tuple[str, str], Edge] = {}
    for store in ordered:
        field = DATA_STORES.get(store.kind)
        if field is None:
            continue
        engine = str(store.attrs.get("Engine") or "")
        port = default_port(engine)
        for gid in _ids(store.attrs.get(field)):
            store_group = groups.get((store.account_id, store.region, gid))
            if store_group is None:
                continue
            for i, rule, ref in _ingress_refs(store_group):
                how = _covers(rule, port)
                confidence = "medium" if how else "low"
                label = how or "port-not-default"
                # A group admitting itself (the default security group's rule) says only that
                # members of the group may talk: named so grouping never joins on it.
                rule_name = "sg-self-reference" if ref == gid else "sg-reference"
                evidence = f"inferred:{rule_name}({gid}[{i}])->{label}({engine or 'unknown'}){at}"
                for sender in senders.get((store.account_id, store.region, ref), []):
                    if sender.node_id == store.node_id:
                        continue
                    e = Edge(
                        sender.node_id, store.node_id, "uses", "inferred", evidence, confidence
                    )
                    held = best.get((e.src, e.dst))
                    if held is None or (_CONFIDENCE[confidence], e) < (
                        _CONFIDENCE[str(held.confidence)],
                        held,
                    ):
                        best[(e.src, e.dst)] = e
    out.extend(best.values())
    return sorted(out)
