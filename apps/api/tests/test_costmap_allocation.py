"""Shared-cost split rules a1 (cost map stage 3, Task 4; founder Q3; ADR-023 section 4).

Nodes and edges come from the fixture accounts through the real collectors and the real graph
(``costmap_accounts`` + ``graph.derive``). Memberships are written out by hand per test, so each
expected share can be computed on paper. ENI ``Status`` follows the EC2 ``NetworkInterface``
shape (available | associated | attaching | in-use | detaching; API_NetworkInterface.html, read
16 Dec 2026).
"""

from __future__ import annotations

import random
from collections.abc import Sequence
from dataclasses import replace
from datetime import date
from decimal import Decimal

import costmap_accounts
import pytest

from cloudoptics.costmap import allocation, discovery
from cloudoptics.costmap.allocation import (
    ALLOCATION_VERSION,
    MembershipRow,
    Override,
    RequestCounts,
    Share,
    running_enis_by_group,
    shares,
)
from cloudoptics.costmap.costjoin import SplitLine
from cloudoptics.costmap.graph import Edge, derive
from cloudoptics.costmap.model import MapNodeRecord

A = "111122223333"
P = f"{A}:us-east-1:"
NAT = P + "nat-0c0m000000000001"
WEB1, WEB2, DEV1 = P + "i-0c0mweb0000000001", P + "i-0c0mweb0000000002", P + "i-0c0mdev0000000001"
ADMIN_ENI = P + "eni-0c0madmin0000001"
ELB = f"arn:aws:elasticloadbalancing:us-east-1:{A}:"
WEB_ALB = P + ELB + "loadbalancer/app/web-alb/1111aaaa2222bbbb"
WEB_TG = P + ELB + "targetgroup/web-tg/0000aaaa00000001"
ADMIN_TG = P + ELB + "targetgroup/admin-tg/0000aaaa00000002"
HOOKS_TG = P + ELB + "targetgroup/hooks-tg/0000aaaa00000003"
ADMIN_API = P + f"arn:aws:ecs:us-east-1:{A}:service/jobs/admin-api"
HOOK = P + f"arn:aws:lambda:us-east-1:{A}:function:admin-hook"
SHARED, WEB, DEV, ADMIN = "g0-shared", "g1-web", "g2-dev", "g3-admin"
PERIOD = (date(2026, 11, 1), date(2026, 11, 30))
OK = RequestCounts({}, "ok")


@pytest.fixture(scope="module")
def messy() -> tuple[list[MapNodeRecord], tuple[Edge, ...]]:
    acct = costmap_accounts.account("messy")
    nodes = list(acct.nodes)
    return nodes, derive(nodes, "s", acct.coverage).edges


def member(group: str, node: str, shared: bool = False) -> MembershipRow:
    return MembershipRow(group, node, "member", None, shared)


def use(group: str, node: str, confidence: str | None = None) -> MembershipRow:
    return MembershipRow(group, node, "shared_use", confidence, False)


def apps() -> list[MembershipRow]:
    """web (two instances), dev (one), admin (its target groups, service, ENI and hook)."""
    return [
        member(WEB, WEB1),
        member(WEB, WEB2),
        member(WEB, WEB_TG),
        member(DEV, DEV1),
        member(ADMIN, ADMIN_TG),
        member(ADMIN, HOOKS_TG),
        member(ADMIN, ADMIN_API),
        member(ADMIN, HOOK),
    ]


def nat_rows(*users: str) -> list[MembershipRow]:
    return [member(SHARED, NAT, shared=True)] + [use(g, NAT) for g in users]


def by(result: Sequence[Share], node: str) -> dict[str, Share]:
    return {s.group_id: s for s in result if s.node_id == node}


def run(  # type: ignore[no-untyped-def]
    messy, rows, *, costs=None, requests=OK, networking=None, overrides=None, nodes=None, edges=None
):
    n, e = messy
    return shares(
        nodes if nodes is not None else n,
        edges if edges is not None else e,
        rows,
        costs or {},
        requests,
        networking or {},
        overrides or {},
        PERIOD,
    )


def test_own_node_share_is_one(messy) -> None:  # type: ignore[no-untyped-def]
    result, stale = run(messy, apps())
    assert stale == ()
    for s in result:
        assert (s.share, s.rule) == (Decimal("1.00000"), "own:a1")
    assert len(result) == len(apps())


def test_low_confidence_use_gets_zero_share(messy) -> None:  # type: ignore[no-untyped-def]
    rows = [*apps(), member(SHARED, NAT, True), use(WEB, NAT), use(DEV, NAT, "low")]
    got = by(run(messy, rows)[0], NAT)
    assert got[DEV].share == Decimal(0)
    assert got[DEV].rule == "excluded_low_confidence:a1"
    assert got[DEV].note == "possible use; not counted in the split"
    # web is the only counted user: its two running ENIs are all the resolved ones.
    assert got[WEB].share + got[SHARED].share == Decimal(1)


def alb_edges(messy, extra: Sequence[Edge] = ()) -> tuple[Edge, ...]:  # type: ignore[no-untyped-def]
    """The messy graph plus the web ALB forwarding to the admin and hooks target groups too, so
    one ALB serves three target groups of two applications."""
    _, edges = messy
    more = [
        Edge(WEB_ALB, ADMIN_TG, "targets", "config", "test"),
        Edge(WEB_ALB, HOOKS_TG, "targets", "config", "test"),
        *extra,
    ]
    return tuple(sorted(set(edges) | set(more)))


def alb_rows() -> list[MembershipRow]:
    return [*apps(), member(SHARED, WEB_ALB, True), use(WEB, WEB_ALB), use(ADMIN, WEB_ALB)]


def test_alb_split_by_request_count(messy) -> None:  # type: ignore[no-untyped-def]
    counts = RequestCounts({WEB_TG: 600, ADMIN_TG: 300, HOOKS_TG: 100}, "ok")
    got = by(run(messy, alb_rows(), requests=counts, edges=alb_edges(messy))[0], WEB_ALB)
    assert got[WEB].share == Decimal("0.60000")
    assert got[ADMIN].share == Decimal("0.40000")
    assert got[SHARED].share == Decimal(0)
    assert got[WEB].rule == "alb_requests:a1"
    assert got[WEB].note == "by requests per target group, 2026-11-01\N{EN DASH}2026-11-30"


def test_tg_targets_in_two_apps_split_evenly(messy) -> None:  # type: ignore[no-untyped-def]
    # The admin target group also targets an ENI that belongs to web: its requests split evenly.
    rows = [*alb_rows(), member(WEB, ADMIN_ENI)]
    counts = RequestCounts({WEB_TG: 600, ADMIN_TG: 300, HOOKS_TG: 100}, "ok")
    got = by(run(messy, rows, requests=counts, edges=alb_edges(messy))[0], WEB_ALB)
    assert got[WEB].share == Decimal("0.75000")  # 600 + 300 / 2
    assert got[ADMIN].share == Decimal("0.25000")  # 300 / 2 + 100


@pytest.mark.parametrize(
    ("status", "counts", "note"),
    [
        ("no_role", {}, "couldn't read request counts (no resource role)"),
        ("over_budget", {}, "couldn't read request counts (daily metrics budget spent)"),
        ("denied", {}, "couldn't read request counts (access denied)"),
        ("error", {}, "couldn't read request counts (error)"),
        ("missing", {}, "couldn't read request counts (not read yet)"),
        ("ok", {WEB_TG: 0, ADMIN_TG: 0, HOOKS_TG: 0}, "no requests in the period"),
    ],
)
def test_alb_split_falls_back_evenly_with_reason(messy, status, counts, note) -> None:  # type: ignore[no-untyped-def]
    got = by(
        run(messy, alb_rows(), requests=RequestCounts(counts, status), edges=alb_edges(messy))[0],
        WEB_ALB,
    )
    assert got[WEB].share == got[ADMIN].share == Decimal("0.50000")
    assert got[WEB].rule == "even_fallback:a1"
    assert got[WEB].note == note


def test_alb_falls_back_when_one_of_its_target_groups_was_not_read(messy) -> None:  # type: ignore[no-untyped-def]
    counts = RequestCounts(
        {WEB_TG: 600, ADMIN_TG: 300},
        "ok",
        {WEB_TG: "ok", ADMIN_TG: "ok", HOOKS_TG: "denied"},
    )
    got = by(run(messy, alb_rows(), requests=counts, edges=alb_edges(messy))[0], WEB_ALB)
    assert got[WEB].share == got[ADMIN].share == Decimal("0.50000")
    assert got[WEB].note == "couldn't read request counts (access denied)"


def test_nlb_split_evenly(messy) -> None:  # type: ignore[no-untyped-def]
    nodes, _ = messy
    alb = next(n for n in nodes if n.node_id == WEB_ALB)
    nlb = replace(alb, kind="nlb", attrs={"Type": "network"})
    got = by(
        run(messy, alb_rows(), nodes=[n for n in nodes if n.node_id != WEB_ALB] + [nlb])[0],
        WEB_ALB,
    )
    assert got[WEB].share == got[ADMIN].share == Decimal("0.50000")
    assert got[WEB].note == "network load balancer: split evenly between 2 applications"


def with_status(nodes: list[MapNodeRecord], statuses: dict[str, str | None]) -> list[MapNodeRecord]:
    out = []
    for n in nodes:
        if n.node_id in statuses:
            attrs = dict(n.attrs)
            if statuses[n.node_id] is None:
                attrs.pop("Status", None)
            else:
                attrs["Status"] = statuses[n.node_id]
            n = replace(n, attrs=attrs)
        out.append(n)
    return out


def test_nat_split_by_running_enis_estimate(messy) -> None:  # type: ignore[no-untyped-def]
    nodes, _ = messy
    stopped = with_status(nodes, {ADMIN_ENI: "available"})
    rows = [*apps(), *nat_rows(WEB, DEV, ADMIN)]
    got = by(run(messy, rows, nodes=stopped)[0], NAT)
    assert got[WEB].share == Decimal("0.66667")
    assert got[DEV].share == Decimal("0.33333")
    assert got[ADMIN].share == Decimal(0)
    assert got[SHARED].share == Decimal(0)
    assert got[WEB].rule == "nat_enis:a1"
    assert got[WEB].note == (
        "estimate: 2 of 3 running network interfaces in subnets that use this NAT gateway"
    )


def test_eni_resolution_order(messy) -> None:  # type: ignore[no-untyped-def]
    nodes, edges = messy
    # Attachment -> the instance's group; the admin ENI has no attachment: the admin target
    # group targets it -> the target group's group.
    counts, unresolved = running_enis_by_group(nodes, edges, apps(), NAT)
    assert (dict(counts), unresolved) == ({WEB: 2, DEV: 1, ADMIN: 1}, 0)
    # Without the target group's membership: the ECS service in the same subnet with the same
    # security groups claims it.
    no_tg = [r for r in apps() if r.node_id != ADMIN_TG]
    counts, unresolved = running_enis_by_group(nodes, edges, no_tg, NAT)
    assert (dict(counts), unresolved) == ({WEB: 2, DEV: 1, ADMIN: 1}, 0)
    # And with neither, it is unresolved.
    neither = [r for r in no_tg if r.node_id != ADMIN_API]
    counts, unresolved = running_enis_by_group(nodes, edges, neither, NAT)
    assert (dict(counts), unresolved) == ({WEB: 2, DEV: 1}, 1)


def test_unresolved_enis_stay_in_shared_group(messy) -> None:  # type: ignore[no-untyped-def]
    rows = [r for r in apps() if r.group_id != ADMIN] + nat_rows(WEB, DEV)
    got = by(run(messy, rows)[0], NAT)
    assert got[WEB].share == Decimal("0.50000")
    assert got[DEV].share == Decimal("0.25000")
    assert got[SHARED].share == Decimal("0.25000")
    assert got[SHARED].rule == "unallocated:a1"


def test_s2_snapshot_without_status_counts_all_enis(messy) -> None:  # type: ignore[no-untyped-def]
    nodes, _ = messy
    old = with_status(nodes, {n.node_id: None for n in nodes if n.kind == "eni"})
    old = with_status(old, {})
    rows = [*apps(), *nat_rows(WEB, DEV, ADMIN)]
    got = by(run(messy, rows, nodes=old)[0], NAT)
    assert got[WEB].share == Decimal("0.50000")
    assert got[WEB].note.endswith("(older map; counted all)")


def nat_costs() -> dict[str, dict[str, Decimal]]:
    return {NAT: {"compute": Decimal(30), "data_processing": Decimal(30)}}


def nat_lines(first: date, web: Decimal, unattributed: Decimal) -> dict[str, tuple[SplitLine, ...]]:
    arn = f"arn:aws:ec2:us-east-1:{A}:natgateway/nat-0c0m000000000001"
    line = SplitLine(
        "networking",
        A,
        "us-east-1",
        arn,
        "i-0c0mweb0000000001",
        "USE1-NatGateway-Bytes",
        web,
        first,
        {},
    )
    return {NAT: (line, replace(line, resource_id=arn, cost_usd=unattributed))}


def test_nat_with_aws_split_uses_bytes_from_aws_and_hours_by_estimate(messy) -> None:  # type: ignore[no-untyped-def]
    rows = [*apps(), *nat_rows(WEB, DEV, ADMIN)]
    lines = nat_lines(date(2026, 11, 1), Decimal(18), Decimal(12))
    got = by(run(messy, rows, costs=nat_costs(), networking=lines)[0], NAT)
    # (hours 30 x 0.5 + 18 + unattributed 12 x 0.5) / 60
    assert got[WEB].share == Decimal("0.65000")
    assert got[DEV].share == got[ADMIN].share == Decimal("0.17500")
    assert got[WEB].rule == "aws_split:a1"
    assert got[WEB].note == "traffic from AWS split cost data (from 2026-11-01); hours by estimate"


def test_partial_month_split_mixes_aws_and_rule_by_day(messy) -> None:  # type: ignore[no-untyped-def]
    rows = [*apps(), *nat_rows(WEB, DEV, ADMIN)]
    # AWS figures from 16 Nov only: 15 of the 30 bytes; the first half keeps the estimate.
    lines = nat_lines(date(2026, 11, 16), Decimal(9), Decimal(6))
    got = by(run(messy, rows, costs=nat_costs(), networking=lines)[0], NAT)
    # (15 + 9 + (6 + 15) x 0.5) / 60 and (7.5 + (6 + 15) x 0.25) / 60
    assert got[WEB].share == Decimal("0.57500")
    assert got[DEV].share == got[ADMIN].share == Decimal("0.21250")
    assert got[WEB].note == (
        "partly from AWS split cost data (from 2026-11-16); before that and hours by estimate"
    )


def test_other_shared_kind_split_evenly(messy) -> None:  # type: ignore[no-untyped-def]
    igw = P + "igw-0c0m000000000001"
    rows = [*apps(), member(SHARED, igw, True), use(WEB, igw), use(DEV, igw), use(ADMIN, igw)]
    got = by(run(messy, rows)[0], igw)
    assert sorted(s.share for s in got.values()) == [
        Decimal(0),
        Decimal("0.33333"),
        Decimal("0.33333"),
        Decimal("0.33334"),
    ]
    assert got[SHARED].share == Decimal(0)
    assert got[WEB].share == Decimal("0.33334")  # equal remainders: the first group id gets it
    assert got[WEB].note == "split evenly between 3 applications"


def test_override_applied_when_group_set_matches(messy) -> None:  # type: ignore[no-untyped-def]
    rows = [*apps(), *nat_rows(WEB, DEV)]
    override = Override({WEB: Decimal("0.9"), DEV: Decimal("0.1")}, 3)
    result, stale = run(messy, rows, overrides={NAT: override})
    got = by(result, NAT)
    assert stale == ()
    assert (got[WEB].share, got[DEV].share, got[SHARED].share) == (
        Decimal("0.90000"),
        Decimal("0.10000"),
        Decimal(0),
    )
    assert got[WEB].rule == "custom:a1" and got[WEB].note == "set by your team"


def test_override_out_of_date_is_reported(messy) -> None:  # type: ignore[no-untyped-def]
    rows = [*apps(), *nat_rows(WEB, DEV, ADMIN)]
    override = Override({WEB: Decimal("0.9"), DEV: Decimal("0.1")}, 3)
    result, stale = run(messy, rows, overrides={NAT: override})
    assert stale == (NAT,)
    assert by(result, NAT)[WEB].rule == "nat_enis:a1"


def test_shares_sum_to_exactly_one(messy) -> None:  # type: ignore[no-untyped-def]
    nodes, edges = messy
    rng = random.Random(1216)  # noqa: S311 - generates test cases, not secrets
    shared_nodes = [n.node_id for n in nodes if n.kind in ("nat_gateway", "igw", "alb", "eigw")]
    groups = [f"g{i}" for i in range(1, 8)]
    for _ in range(200):
        rows: list[MembershipRow] = list(apps())
        for node in shared_nodes:
            users = rng.sample([*groups, WEB, DEV, ADMIN], rng.randint(0, 6))
            rows.append(member(SHARED, node, True))
            rows += [use(g, node, rng.choice([None, "high", "low"])) for g in users]
        counts = RequestCounts(
            {tg: rng.randint(0, 1000) for tg in (WEB_TG, ADMIN_TG, HOOKS_TG)},
            rng.choice(["ok", "ok", "denied"]),
        )
        overrides = {}
        if rng.random() < 0.3:
            raw = [Decimal(rng.randint(1, 99)) for _ in range(3)]
            total = sum(raw)
            overrides[NAT] = Override(
                {
                    g: (v / total).quantize(Decimal("0.00001"))
                    for g, v in zip(groups[:3], raw, strict=True)
                },
                1,
            )
        result, _ = shares(
            nodes, alb_edges(messy), rows, nat_costs(), counts, {}, overrides, PERIOD
        )
        assert len(result) == len(rows)
        totals: dict[str, Decimal] = {}
        for s in result:
            assert Decimal(0) <= s.share <= Decimal(1)
            assert s.share == s.share.quantize(Decimal("0.00001"))
            totals[s.node_id] = totals.get(s.node_id, Decimal(0)) + s.share
        assert set(totals.values()) == {Decimal("1.00000")}
    del edges


def test_rule_carries_version_and_note_template(messy) -> None:  # type: ignore[no-untyped-def]
    rows = [*apps(), *nat_rows(WEB, DEV, ADMIN), member(SHARED, WEB_ALB, True), use(WEB, WEB_ALB)]
    result, _ = run(messy, rows)
    assert ALLOCATION_VERSION == "a1"
    for s in result:
        rule, version = s.rule.split(":")
        assert version == "a1" and rule in allocation.RULES
        assert 0 < len(s.note) <= 200
        assert "FinOps" not in s.note and "showback" not in s.note


def test_shares_ignore_input_order(messy) -> None:  # type: ignore[no-untyped-def]
    nodes, edges = messy
    rows = [*apps(), *nat_rows(WEB, DEV, ADMIN), member(SHARED, WEB_ALB, True), use(WEB, WEB_ALB)]
    expected = run(messy, rows)
    rng = random.Random(7)  # noqa: S311 - shuffles test data, not security
    for _ in range(20):
        r, n, e = list(rows), list(nodes), list(edges)
        rng.shuffle(r)
        rng.shuffle(n)
        rng.shuffle(e)
        assert run(messy, r, nodes=n, edges=tuple(e)) == expected


def test_eni_status_collected() -> None:
    nodes = costmap_accounts.load("messy")
    enis = [n for n in nodes if n.kind == "eni"]
    assert enis and {n.attrs.get("Status") for n in enis} == {"in-use"}


def test_collector_version_s3() -> None:
    assert discovery.COLLECTOR_VERSION == "s3.0"
