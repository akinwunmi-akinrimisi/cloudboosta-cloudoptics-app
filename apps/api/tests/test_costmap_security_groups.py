"""Security group edges (``allowed``, config) and inferred data-store links (``uses``,
inferred): ADR-023 section 3, stage 2 Task 4.

Most tests run over the ``messy`` and ``three_tier`` fixture accounts; ECS and EKS sources,
which the fixtures do not wire to a data store, are tested as one rule each on small nodes.
"""

from __future__ import annotations

from typing import Any

from costmap_accounts import ACCOUNT, REGION, account

from cloudoptics.costmap import security_groups
from cloudoptics.costmap.graph import Edge, derive
from cloudoptics.costmap.model import MapNodeRecord, node_id

SNAP = "0193aaaa-0000-7000-8000-000000000002"


def nid(native: str) -> str:
    return node_id(ACCOUNT, REGION, native)


def edges(name: str) -> tuple[Edge, ...]:
    acct = account(name)
    return derive(acct.nodes, SNAP, acct.coverage).edges


def find(found: tuple[Edge, ...], src: str, dst: str, kind: str) -> Edge | None:
    hits = [e for e in found if (e.src, e.dst, e.kind) == (src, dst, kind)]
    return hits[0] if hits else None


def test_sg_reference_gives_allowed_edge() -> None:
    found = edges("messy")
    e = find(found, nid("sg-0c0mweb000000001"), nid("sg-0c0mdb0000000001"), "allowed")
    assert e is not None
    assert (e.provenance, e.confidence) == ("config", None)
    assert e.evidence.startswith("ec2:DescribeSecurityGroupRules#SecurityGroupRules[")
    assert "ReferencedGroupInfo.GroupId" in e.evidence and e.evidence.endswith(f"@{SNAP}")
    # The ALB's group lets web in on 80: allowed from the ALB's group to the web group.
    assert find(found, nid("sg-0c0malb000000001"), nid("sg-0c0mweb000000001"), "allowed")


def test_db_reached_on_default_port_is_medium() -> None:
    acct = account("three_tier")
    found = derive(acct.nodes, SNAP, acct.coverage).edges
    db = acct.named("rds_instance", "shop-db").node_id
    for web in ("i-0a3tweb00000000001", "i-0a3tweb00000000002"):
        e = find(found, nid(web), db, "uses")
        assert e is not None
        assert (e.provenance, e.confidence) == ("inferred", "medium")
    # MySQL in the messy account, on 3306.
    messy = account("messy")
    mysql = messy.named("rds_instance", "shop-db").node_id
    e = find(edges("messy"), nid("i-0c0mweb0000000001"), mysql, "uses")
    assert e is not None and e.confidence == "medium"


def test_reference_on_other_port_is_low() -> None:
    messy = account("messy")
    eks = messy.named("eks_cluster", "analytics").node_id
    # The reports group lets itself in on 443 only; Aurora PostgreSQL listens on 5432.
    for store in ("rds_instance", "reports-1"), ("rds_cluster", "reports-cluster"):
        e = find(edges("messy"), eks, messy.named(*store).node_id, "uses")
        assert e is not None
        assert (e.provenance, e.confidence) == ("inferred", "low")
        assert "port-not-default(aurora-postgresql)" in e.evidence
    # The dev box's group is named by no data store rule: no link at all.
    dev = nid("i-0c0mdev0000000001")
    assert not [e for e in edges("messy") if e.kind == "uses" and e.src == dev]


def test_cidr_rule_gives_no_edge() -> None:
    found = edges("messy")
    # sg-db also allows 10.1.0.0/16 on 3306 and the ALB group allows 0.0.0.0/0 on 80: neither
    # names a group, so nothing is linked by them.
    sources = {e.src for e in found if e.kind == "allowed"}
    assert all(s.split(":")[-1].startswith("sg-") for s in sources)
    alb = account("messy").named("alb", "web-alb").node_id
    assert not [e for e in found if e.kind == "uses" and e.src == alb]


def test_egress_rules_ignored() -> None:
    found = edges("messy")
    # web has an egress rule naming the db group: it gives no db -> web link.
    assert find(found, nid("sg-0c0mdb0000000001"), nid("sg-0c0mweb000000001"), "allowed") is None


def test_all_traffic_rule_counts() -> None:
    messy = account("messy")
    cache = messy.named("elasticache", "sessions").node_id
    e = find(edges("messy"), nid("i-0c0mweb0000000002"), cache, "uses")
    assert e is not None and e.confidence == "medium"
    assert "all-traffic" in e.evidence


def _sg(gid: str, rules: list[dict[str, Any]]) -> MapNodeRecord:
    return MapNodeRecord(
        node_id=nid(gid),
        kind="security_group",
        native_id=gid,
        account_id=ACCOUNT,
        region=REGION,
        attrs={"GroupName": gid, "Rules": rules},
    )


def _db(engine: str = "postgres", sg: str = "sg-db") -> MapNodeRecord:
    arn = f"arn:aws:rds:{REGION}:{ACCOUNT}:db:{engine}-db"
    return MapNodeRecord(
        node_id=nid(arn),
        kind="rds_instance",
        native_id=arn,
        account_id=ACCOUNT,
        region=REGION,
        attrs={"Engine": engine, "VpcSecurityGroupIds": [sg]},
    )


def _ingress(ref: str, port: int, proto: str = "tcp") -> dict[str, Any]:
    return {
        "IsEgress": False,
        "IpProtocol": proto,
        "FromPort": port,
        "ToPort": port,
        "ReferencedGroupId": ref,
    }


def test_ecs_and_eks_sgs_are_sources() -> None:
    svc = MapNodeRecord(
        node_id=nid("svc"),
        kind="ecs_service",
        native_id="svc",
        account_id=ACCOUNT,
        region=REGION,
        attrs={"networkConfiguration": {"awsvpcConfiguration": {"securityGroups": ["sg-ecs"]}}},
    )
    eks = MapNodeRecord(
        node_id=nid("cluster"),
        kind="eks_cluster",
        native_id="cluster",
        account_id=ACCOUNT,
        region=REGION,
        attrs={"resourcesVpcConfig": {"securityGroupIds": ["sg-eks"]}},
    )
    db = _db()
    nodes = [svc, eks, db, _sg("sg-db", [_ingress("sg-ecs", 5432), _ingress("sg-eks", 5432)])]
    nodes += [_sg("sg-ecs", []), _sg("sg-eks", [])]
    found = tuple(security_groups.edges(nodes, SNAP))
    for src in (svc, eks):
        e = find(found, src.node_id, db.node_id, "uses")
        assert e is not None and e.confidence == "medium"


def test_engine_default_ports() -> None:
    ports = security_groups.DEFAULT_PORTS
    assert security_groups.default_port("aurora-mysql") == 3306
    assert security_groups.default_port("mariadb") == 3306
    assert security_groups.default_port("aurora-postgresql") == 5432
    assert security_groups.default_port("oracle-ee") == 1521
    assert security_groups.default_port("sqlserver-se") == 1433
    assert security_groups.default_port("db2-se") == 50000
    assert security_groups.default_port("redis") == 6379
    assert security_groups.default_port("valkey") == 6379
    assert security_groups.default_port("memcached") == 11211
    assert security_groups.default_port("neptune") is None
    assert ports  # documented in the module


def test_port_range_covering_default_is_medium() -> None:
    web = MapNodeRecord(
        node_id=nid("i-1"),
        kind="ec2_instance",
        native_id="i-1",
        account_id=ACCOUNT,
        region=REGION,
        attrs={"SecurityGroupIds": ["sg-web"]},
    )
    ranged = {**_ingress("sg-web", 5000), "ToPort": 6000}
    db = _db()
    nodes = [web, db, _sg("sg-db", [ranged]), _sg("sg-web", [])]
    [uses] = [e for e in security_groups.edges(nodes, SNAP) if e.kind == "uses"]
    assert uses.confidence == "medium"


def test_inferred_evidence_names_rule() -> None:
    found = edges("messy")
    inferred = [e for e in found if e.provenance == "inferred"]
    assert inferred
    for e in inferred:
        assert e.kind == "uses"
        # The reports group admits itself on 443: named as a self-reference (never joins).
        assert e.evidence.startswith(
            ("inferred:sg-reference(sg-", "inferred:sg-self-reference(sg-")
        )
        assert "->" in e.evidence and e.evidence.endswith(f"@{SNAP}")
    e = find(
        found,
        nid("i-0c0mweb0000000001"),
        account("messy").named("rds_instance", "shop-db").node_id,
        "uses",
    )
    assert e is not None
    assert (
        e.evidence == f"inferred:sg-reference(sg-0c0mdb0000000001[0])->default-port(mysql)@{SNAP}"
    )


def test_medium_wins_over_low_for_one_pair() -> None:
    web = MapNodeRecord(
        node_id=nid("i-1"),
        kind="ec2_instance",
        native_id="i-1",
        account_id=ACCOUNT,
        region=REGION,
        attrs={"SecurityGroupIds": ["sg-web"]},
    )
    db = _db()
    rules = [_ingress("sg-web", 22), _ingress("sg-web", 5432)]
    nodes = [web, db, _sg("sg-db", rules), _sg("sg-web", [])]
    [uses] = [e for e in security_groups.edges(nodes, SNAP) if e.kind == "uses"]
    assert uses.confidence == "medium"
    assert "sg-db[1]" in uses.evidence
