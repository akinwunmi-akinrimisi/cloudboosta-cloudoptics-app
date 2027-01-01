"""Facts the report job joins from the snapshot and the bill (plan Task 25, ``deploy/joined.py``).

Hard requirements from the reviews of #176 and #177: ``node.az_ids``, ``node.ebs_gb_per_instance``,
``node.db_class``, ``node.instance_type``, ``node.alb_sole_user``, the DynamoDB kind, and the bill
(``qty:<driver>``, effective and list cost, commitment-covered cost over a 730-hour month,
``bill.read``). Every attribute name here is the AWS API's (DescribeInstances, DescribeVolumes,
DescribeSubnets, DescribeAutoScalingGroups, DescribeDBInstances, DescribeTable)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from deploy_helpers import EC2_T3_LARGE, card, lambda_rows, row, workload

from cloudoptics.costmap.deploy.gate import Billed, PricedLine, billed_quantities
from cloudoptics.costmap.deploy.joined import (
    bill_facts,
    bill_option,
    history_of,
    lb_reach,
    snapshot_facts,
)
from cloudoptics.costmap.deploy.types import db_fact_kind
from cloudoptics.costmap.model import MapNodeRecord, ScalingRow
from cloudoptics.costmap.options.catalogue import load_catalogue
from cloudoptics.costmap.options.rates import CouldntPrice

ACCT = "111122223333"
REGION = "us-east-1"
ASG = f"aws:{ACCT}:{REGION}:asg:web"
CAT = load_catalogue()


def node(kind: str, native: str, **attrs: Any) -> MapNodeRecord:
    return MapNodeRecord(
        node_id=f"aws:{ACCT}:{REGION}:{native}",
        kind=kind,
        native_id=native,
        account_id=ACCT,
        region=REGION,
        attrs=attrs,
    )


def asg_snapshot(
    *, roots: dict[str, tuple[str | None, int | None]] | None = None
) -> dict[str, MapNodeRecord]:
    """Two instances in a group, each with a root volume, and two subnets in two AZs."""
    roots = roots if roots is not None else {"i-1": ("vol-1", 0), "i-2": ("vol-2", 0)}
    out: dict[str, MapNodeRecord] = {}
    for inst, (vol, nonroot) in roots.items():
        attrs: dict[str, Any] = {"InstanceType": "m5.large"}
        if nonroot is not None:
            attrs["NonRootVolumes"] = nonroot
        if vol is not None and nonroot is None:
            attrs["RootVolumeId"] = vol
        n = node("ec2_instance", inst, **attrs)
        out[n.node_id] = n
    sizes = {"vol-1": 8, "vol-2": 20, "vol-3": 500}
    for vol, gb in sizes.items():
        owner = {"vol-1": "i-1", "vol-2": "i-2", "vol-3": "i-2"}[vol]
        v = node("ebs_volume", vol, Size=gb, InstanceIds=[owner])
        out[v.node_id] = v
    for subnet, az in (("subnet-a", "use1-az1"), ("subnet-b", "use1-az4")):
        s = node("subnet", subnet, AvailabilityZoneId=az)
        out[s.node_id] = s
    return out


def asg_workload(nodes: dict[str, MapNodeRecord]) -> Any:
    own = tuple(n for n, r in nodes.items() if r.kind in ("ec2_instance", "ebs_volume"))
    return workload(primary=ASG, nodes=(ASG, *own))


def asg_row(zone: str | None, coverage: str = "ok") -> ScalingRow:
    config: dict[str, Any] = {"MinSize": 2}
    if zone is not None:
        config["VPCZoneIdentifier"] = zone
    return ScalingRow(ASG, "asg", config, coverage)  # type: ignore[arg-type]


def test_az_ids_are_the_groups_subnets_zone_ids() -> None:
    nodes = asg_snapshot()
    w = asg_workload(nodes)
    got = snapshot_facts(w, nodes, [asg_row("subnet-b,subnet-a")], {})
    assert got["node.az_ids"] == "use1-az1,use1-az4"
    assert got["node.instance_type"] == "m5.large"
    # A subnet the snapshot doesn't hold, or settings not read: unknown, never a partial list.
    assert snapshot_facts(w, nodes, [asg_row("subnet-a,subnet-z")], {})["node.az_ids"] is None
    assert snapshot_facts(w, nodes, [asg_row("subnet-a", "denied")], {})["node.az_ids"] is None
    assert snapshot_facts(w, nodes, [], {})["node.az_ids"] is None


def test_root_volume_size_is_the_largest_root_disk() -> None:
    # i-2 has a 500 GB data disk too; its root disk (named by RootVolumeId) is 20 GB.
    nodes = asg_snapshot(roots={"i-1": ("vol-1", 0), "i-2": ("vol-2", None)})
    assert snapshot_facts(asg_workload(nodes), nodes, [], {})["node.ebs_gb_per_instance"] == 20.0
    # An instance with a data disk and no root volume id: we can't tell which is the root.
    nodes = asg_snapshot(roots={"i-1": ("vol-1", 0), "i-2": (None, 1)})
    assert snapshot_facts(asg_workload(nodes), nodes, [], {})["node.ebs_gb_per_instance"] is None
    # Disks never read (NonRootVolumes unknown, no root id): unknown.
    nodes = asg_snapshot(roots={"i-1": (None, None), "i-2": ("vol-2", 0)})
    assert snapshot_facts(asg_workload(nodes), nodes, [], {})["node.ebs_gb_per_instance"] is None


def test_db_facts_kind_class_engine_and_licence() -> None:
    cluster = node("rds_cluster", "aurora-cluster", Engine="aurora-postgresql")
    writer = node(
        "rds_instance", "w", DBInstanceClass="db.r6g.large", LicenseModel="postgresql-license"
    )
    reader = node(
        "rds_instance", "r", DBInstanceClass="db.r6g.large", LicenseModel="postgresql-license"
    )
    odd = node("rds_instance", "o", DBInstanceClass="db.r6g.xlarge")
    nodes = {n.node_id: n for n in (cluster, writer, reader, odd)}
    w = workload(kind="db", primary=cluster.node_id, nodes=tuple(nodes))
    got = snapshot_facts(w, nodes, [], {})
    assert got["workload.kind"] == "aurora"
    # Review #262 B1: M23 prices one class's hours, so an Aurora cluster's class is the one its
    # instances share; two classes, or a Serverless v2 instance, leave it unknown.
    assert got["node.db_class"] is None
    assert got["node.db_engine"] == "aurora-postgresql"
    assert got["node.db_licence"] is None  # one instance's licence unread: unknown
    same = {n.node_id: n for n in (cluster, writer, reader)}
    w = workload(kind="db", primary=cluster.node_id, nodes=tuple(same))
    assert snapshot_facts(w, same, [], {})["node.db_class"] == "db.r6g.large"
    serverless = node("rds_instance", "s", DBInstanceClass="db.serverless")
    for mix in ((writer, serverless), (serverless,)):
        some = {n.node_id: n for n in (cluster, *mix)}
        w = workload(kind="db", primary=cluster.node_id, nodes=tuple(some))
        assert snapshot_facts(w, some, [], {})["node.db_class"] is None
    single = node("rds_instance", "db", Engine="mysql", DBInstanceClass="db.m6g.large",
                  LicenseModel="general-public-license")  # fmt: skip
    w = workload(kind="db", primary=single.node_id)
    got = snapshot_facts(w, {single.node_id: single}, [], {})
    assert (got["workload.kind"], got["node.db_licence"]) == ("rds", "general-public-license")
    assert got["node.db_class"] == "db.m6g.large"


@pytest.mark.parametrize(
    ("mode", "want"),
    [("PAY_PER_REQUEST", "on_demand"), ("PROVISIONED", "provisioned"), (None, None)],
)
def test_dynamodb_table_is_workload_kind_dynamodb(mode: str | None, want: str | None) -> None:
    """#177 review: a db workload with a DynamoDB table is ``workload.kind = dynamodb``, so M35 and
    M36 can detect from real data; its billing mode is DescribeTable's BillingModeSummary."""
    attrs = {"BillingMode": mode} if mode else {}
    table = node("dynamodb_table", "table/orders", **attrs)
    w = workload(kind="db", primary=table.node_id)
    got = snapshot_facts(w, {table.node_id: table}, [], {})
    assert got["workload.kind"] == "dynamodb"
    assert got["workload.ddb_mode"] == want
    assert db_fact_kind("dynamodb_table") == "dynamodb"
    assert db_fact_kind("rds_cluster", None) is None
    assert db_fact_kind("rds_cluster", "mysql") == "rds"  # a Multi-AZ DB cluster


@pytest.mark.parametrize(
    ("attrs", "want"),
    [
        ({"ReadCapacityUnits": 5, "WriteCapacityUnits": 5}, "provisioned"),
        ({"ReadCapacityUnits": 0, "WriteCapacityUnits": 0}, "on_demand"),
        ({"ReadCapacityUnits": 5}, None),
        ({"ReadCapacityUnits": 0, "WriteCapacityUnits": 3}, None),
        ({}, None),
        # The summary wins when it is there.
        (
            {"BillingMode": "PAY_PER_REQUEST", "ReadCapacityUnits": 0, "WriteCapacityUnits": 0},
            "on_demand",
        ),
        (
            {"BillingMode": "PROVISIONED", "ReadCapacityUnits": 1, "WriteCapacityUnits": 1},
            "provisioned",
        ),
    ],
)
def test_dynamodb_mode_from_capacity_units_without_a_summary(
    attrs: dict[str, object], want: str | None
) -> None:
    """Fix round 1, 9: DescribeTable's BillingModeSummary may be missing (a table never switched
    to on-demand). ProvisionedThroughputDescription documents 0 read and write units for an
    on-demand table, and ProvisionedThroughput a minimum of 1 for a provisioned one (read 23 Dec
    2026), so the units tell the mode; anything else stays unknown."""
    table = node("dynamodb_table", "table/orders", **attrs)
    w = workload(kind="db", primary=table.node_id)
    assert snapshot_facts(w, {table.node_id: table}, [], {})["workload.ddb_mode"] == want


def test_alb_sole_user() -> None:
    nodes = asg_snapshot()
    alb = node("alb", "alb/app")
    nodes[alb.node_id] = alb
    w = asg_workload(nodes)
    w = workload(primary=ASG, nodes=w.node_ids, front=(alb.node_id,))
    i1 = f"aws:{ACCT}:{REGION}:i-1"
    assert snapshot_facts(w, nodes, [], {alb.node_id: frozenset({i1})})["node.alb_sole_user"]
    other = frozenset({i1, f"aws:{ACCT}:{REGION}:i-9"})
    assert snapshot_facts(w, nodes, [], {alb.node_id: other})["node.alb_sole_user"] is False
    # Targets not all seen (``lb_reach`` gives None): unknown, never True (fix round 1, 2).
    assert snapshot_facts(w, nodes, [], {alb.node_id: None})["node.alb_sole_user"] is None
    assert snapshot_facts(w, nodes, [], {})["node.alb_sole_user"] is None
    # No ALB in front: not applicable (unknown).
    assert snapshot_facts(asg_workload(nodes), nodes, [], {})["node.alb_sole_user"] is None


TG = "tg-web"


def test_lb_reach_peered_vpc_ip_target_is_unknown() -> None:
    """Fix round 1, 2: an IP target in a peered VPC (or on premises) resolves to no interface,
    so the graph makes no edge for it (graph.py drops it). The group's own list still names it:
    the ALB's targets are not all seen, so the fact is unknown, not "sole user"."""
    i1 = f"aws:{ACCT}:{REGION}:i-1"
    listed = {TG: [{"Id": "10.0.1.5", "Port": 80}, {"Id": "172.31.9.9", "Port": 80}]}
    reach = lb_reach({"alb": {TG}}, {TG: {i1}}, listed)
    assert reach == {"alb": None}
    # Every listed target became an edge: the set is known.
    both = {TG: [{"Id": "10.0.1.5", "Port": 80}, {"Id": "10.0.1.5", "Port": 8080}]}
    assert lb_reach({"alb": {TG}}, {TG: {i1}}, both) == {"alb": frozenset({i1})}
    # Target health wasn't read (no list), or the ALB has no target group edge: unknown.
    assert lb_reach({"alb": {TG}}, {TG: {i1}}, {TG: None}) == {"alb": None}
    assert lb_reach({"alb": set()}, {}, {}) == {"alb": None}


def line(usage: str, qty: str, listed: str | None = None, **kw: Any) -> PricedLine:
    return PricedLine(
        "n1",
        usage,
        Decimal(qty),
        None if listed is None else Decimal(listed),
        listed is not None,
        "AmazonEC2",
        **kw,
    )


def test_bill_facts_are_a_730_hour_month() -> None:
    """30 days of 720 instance hours: 730 a month. Effective, list and commitment-covered cost
    scale the same way (#176 review: ``bill.commitment_covered_usd`` is a 730-hour month)."""
    lines = [
        line(
            "USE1-BoxUsage:t3.large",
            "720",
            "60",
            effective_cost_usd=Decimal("45"),
            covered_usd=Decimal("30"),
        )
    ]
    rates = card(row("AmazonEC2", "T3L", "0.0832", EC2_T3_LARGE))
    linux = {"$operating_system": "Linux"}
    billed = billed_quantities(lines, CAT.options["ec2_on_demand"], REGION, rates, context=linux)
    assert isinstance(billed, Billed)
    got = bill_facts(lines, billed, 30)
    assert got["read"] is True
    assert got["qty:instance_hours"] == Decimal("730.000000")
    assert got["list_cost_usd"] == Decimal("60.833333")
    assert got["effective_cost_usd"] == Decimal("45.625000")
    assert got["commitment_covered_usd"] == Decimal("30.416667")


def test_bill_facts_never_partial_sums() -> None:
    """X9: a line without list cost, or loaded before the commitment columns, leaves that
    figure out; a bill we couldn't tell apart gives no quantity (fail closed)."""
    lines = [
        line("USE1-BoxUsage:t3.large", "10", "1", effective_cost_usd=Decimal(1)),
        line("USE1-DataTransfer-Out-Bytes", "5", None, effective_cost_usd=Decimal(1)),
    ]
    got = bill_facts(lines, CouldntPrice("many_skus", "x"), 30)
    assert got == {"read": False, "effective_cost_usd": Decimal("2.027778")}
    assert bill_facts([], None, 30) == {
        "read": False,
        "effective_cost_usd": Decimal(0),
        "list_cost_usd": Decimal(0),
        "commitment_covered_usd": Decimal(0),
    }


def test_billed_quantities_reads_tiered_lambda_and_fails_closed() -> None:
    """A tiered GB-second SKU still names its driver (no rate is read). Two SKUs for one line
    (an unpinned operating system) is ``many_skus``, never a guess."""
    lam = CAT.options["lambda_event"]
    rates = card(*lambda_rows(tiered=True))
    lines = [
        PricedLine("f", "USE1-Lambda-GB-Second", Decimal(100), Decimal(1), True, "AWSLambda"),
        PricedLine("f", "USE1-Request", Decimal(7), Decimal(1), True, "AWSLambda"),
        PricedLine("f", "USE1-DataTransfer-Out", Decimal(3), Decimal(1), True, "AWSLambda"),
    ]
    got = billed_quantities(lines, lam, REGION, rates)
    assert isinstance(got, Billed)
    assert got.quantity == {"gb_seconds": Decimal(100), "requests": Decimal(7)}
    windows = {**EC2_T3_LARGE, "operatingSystem": "Windows"}
    rates = card(row("AmazonEC2", "L", "0.08", EC2_T3_LARGE), row("AmazonEC2", "W", "0.1", windows))
    ec2 = [line("USE1-BoxUsage:t3.large", "10", "1")]
    got2 = billed_quantities(ec2, CAT.options["ec2_on_demand"], REGION, rates)
    assert isinstance(got2, CouldntPrice) and got2.reason == "many_skus"
    pinned = billed_quantities(
        ec2, CAT.options["ec2_on_demand"], REGION, rates, context={"$operating_system": "Linux"}
    )
    assert isinstance(pinned, Billed) and pinned.quantity == {"instance_hours": Decimal(10)}


def test_extended_support_hours_from_the_eks_driver() -> None:
    billed = Billed({"standard_cluster_hours": Decimal(720)}, {}, frozenset({"standard"}))
    assert bill_facts([], billed, 30)["extended_support_hours"] == Decimal(0)
    billed = Billed({"extended_cluster_hours": Decimal(720)}, {}, frozenset({"extended"}))
    assert bill_facts([], billed, 30)["extended_support_hours"] == Decimal("730.000000")


def test_bill_option_by_kind() -> None:
    assert bill_option("asg", None) == "ec2_on_demand"
    assert bill_option("ecs_service", "fargate") == "ecs_fargate"
    assert bill_option("ecs_service", None) is None
    assert bill_option("aurora", None) == "aurora_provisioned"
    assert bill_option(None, None) is None


def test_history_local_hours_and_month_start() -> None:
    """The month's hour 0 is local midnight of the first of the last 30 complete local days
    (plan Task 25), each hour carries its local hour, across a clock change."""
    start = datetime(2026, 9, 1, tzinfo=UTC)
    end = datetime(2026, 12, 1, tzinfo=UTC)
    hours = int((end - start).total_seconds() // 3600)
    values = tuple(float(h % 24) for h in range(hours))
    got = history_of(values, start, end, "Europe/London")
    assert got is not None
    assert len(got.demand_h) == len(got.local_hour) == 57 * 24
    # 5 Oct 00:00 UTC is 01:00 in London (BST); the clocks go back on 25 Oct.
    assert got.local_hour[0] == 1
    assert got.demand_h[0] == float((end - timedelta(days=57) - start).days * 24 % 24)
    m0 = datetime(2026, 11, 1, tzinfo=ZoneInfo("Europe/London")).astimezone(UTC)
    assert got.month_start_how == m0.weekday() * 24 + m0.hour
    ny = history_of(values, start, end, "America/New_York")
    assert ny is not None
    assert ny.local_hour[0] == 20  # 4 Oct 20:00 EDT
    # 30 Nov isn't complete in New York by 1 Dec 00:00 UTC: the last whole day is 29 Nov,
    # so the month starts on 31 Oct, still on EDT.
    m0 = datetime(2026, 10, 31, tzinfo=ZoneInfo("America/New_York")).astimezone(UTC)
    assert ny.month_start_how == m0.weekday() * 24 + m0.hour == m0.weekday() * 24 + 4
    # A series that ends before the period: no history.
    assert history_of(values[:-1], start, end, "UTC") is None


def test_rds_reservation_compared_with_engine_and_licence() -> None:
    """Plan Task 25: ``carries_over`` gets the database's engine and licence from the snapshot
    (DescribeDBInstances Engine and LicenseModel); unknown is not a match."""
    from dataclasses import replace

    from test_deploy_replatform import ctx

    from cloudoptics.costmap.deploy.types import Held

    ri = Held(
        "ri-1",
        "rds_ri",
        Decimal("0.2"),
        datetime(2027, 6, 1, tzinfo=UTC),
        "db.r6g",
        REGION,
        engine="postgresql",
        licence=None,
    )
    c = ctx("db")
    assert not c.carries(ri, "rds_instance", "", "db.r6g.large")
    c = replace(c, extra_facts={**c.extra_facts, "node.db_engine": "postgres"})
    assert c.carries(ri, "rds_instance", "", "db.r6g.large")
    c = replace(c, extra_facts={**c.extra_facts, "node.db_engine": "mysql"})
    assert not c.carries(ri, "rds_instance", "", "db.r6g.large")
    byol = replace(ri, engine="oracle-ee", licence="bring-your-own-license", family="db.r6g")
    c = replace(c, extra_facts={**c.extra_facts, "node.db_engine": "oracle-ee"})
    assert not c.carries(byol, "rds_instance", "", "db.r6g.large")  # licence unread
    c = replace(c, extra_facts={**c.extra_facts, "node.db_licence": "bring-your-own-license"})
    assert c.carries(byol, "rds_instance", "", "db.r6g.large")


EKS_STD = row("AmazonEKS", "SKU-EKS-STD", "0.10", {"usagetype": "USE1-AmazonEKS-Hours:perCluster"})
EKS_EXT = row(
    "AmazonEKS", "SKU-EKS-EXT", "0.60", {"usagetype": "USE1-AmazonEKS-Hours:extendedSupport"}
)


@pytest.mark.parametrize("broken", ["stale", "refresh_failed"])
def test_eks_bill_with_unreadable_prices_is_not_read(broken: str) -> None:
    """Fix round 1, 3 (#176 I2): EKS price rows that are stale or failed to refresh can't
    classify the cluster's lines, so the bill is not "read whole": M22 is couldn't check, never
    silently zero extended-support hours."""
    from test_deploy_tune import build, run

    rates = card(EKS_STD, EKS_EXT)
    if broken == "stale":
        rates = replace(rates, today=rates.today + timedelta(days=60))
    else:
        # The refresh failed and no rows were cached: the term is passed over (``_line_skus``).
        rates = replace(card(), failed=frozenset({("AmazonEKS", REGION)}))
    lines = [line("USE1-AmazonEKS-Hours:extendedSupport", "720", "432")]
    billed = billed_quantities(lines, CAT.options["eks_control_plane"], REGION, rates)
    assert isinstance(billed, CouldntPrice)
    bill = bill_facts(lines, billed, 30)
    assert bill["read"] is False and "extended_support_hours" not in bill
    got = run(build("m22", bill=bill), ("M22",))["M22"]
    assert (got.status, got.reason_key) == ("couldnt_check", "bill")
    # Readable rows: the hours are counted and M22 is worked out.
    fine = billed_quantities(
        lines, CAT.options["eks_control_plane"], REGION, card(EKS_STD, EKS_EXT)
    )
    assert isinstance(fine, Billed)
    assert bill_facts(lines, fine, 30)["read"] is True
