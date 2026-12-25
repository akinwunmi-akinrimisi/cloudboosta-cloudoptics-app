"""The application diagram route (cost map stage 4 Task 4; ADR-023 sections 7, 9 and 11).

Real database with row-level security, as in ``test_costmap_cost_routes``: a fixture account
stored, built and costed from a ``tools/cur-fixture`` bill, read through the HTTP route. The
last test writes the captures the web types and icon map are checked against.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from costmap_accounts import account
from costmap_bills import bill, three_tier_resources
from httpx import AsyncClient
from test_connect_invites import admin_email, gcp, link_token, opened, outbox, send  # noqa: F401
from test_costmap_build import stored
from test_costmap_cost_routes import (
    NAT,
    WEB1,
    W,
    app_costs,
    listing,
    member_group,
    users,
    with_batch,
    without_node_ids,
    workspace,
)
from test_costmap_costs import messy_bill
from test_costmap_group_routes import WEB_FIXTURES, stable
from test_costmap_routes import as_role
from test_digest import gbp_rates
from test_ingestion import connected

from cloudoptics.costmap import build, diagram, diagram_routes, graph
from cloudoptics.costmap.model import INFRA_KINDS, MEMBER_KINDS
from cloudoptics.platform.settings import get_settings

MONEY = ("totalUsd", "notDrawnUsd", "notTiedUsd", "roundingUsd")
NODE_MONEY = ("nodeCostUsd", "allocatedUsd")


async def get_diagram(client: AsyncClient, w: W, gid: str, headers: Any = None) -> Any:
    r = await client.get(f"{w.base}/applications/{gid}/diagram", headers=headers or w.headers)
    assert r.status_code == 200, r.text
    return r.json()


def drawn_sum(d: dict[str, Any]) -> Decimal:
    return sum(
        (Decimal(n["allocatedUsd"]) for n in d["nodes"] if n["allocatedUsd"] is not None),
        Decimal(0),
    )


def node(d: dict[str, Any], node_id: str) -> dict[str, Any]:
    [found] = [n for n in d["nodes"] if n["nodeId"] == node_id]
    return found


async def test_diagram_three_tier_boxes_nodes_edges(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    w = await workspace(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    d = await get_diagram(client, w, member_group(owner_sql, w, WEB1))
    assert d["diagramVersion"] == "d2" and d["costState"] == "ready"
    assert d["snapshotId"] == str(w.snapshot) and d["snapshotAt"]
    kinds = {b["kind"] for b in d["boxes"]}
    assert {"aws_cloud", "region", "vpc", "az", "subnet", "internet"} <= kinds
    parents = {b["boxId"]: b["parent"] for b in d["boxes"]}
    seen: set[str] = set()
    for b in d["boxes"]:  # parents first
        assert b["parent"] is None or b["parent"] in seen
        seen.add(b["boxId"])
    web = node(d, WEB1)
    assert web["kind"] == "ec2_instance" and web["label"] == "shop-web-1"
    assert parents[web["boxId"]].startswith("az:")
    assert web["role"] == "member" and web["shortId"] == "i-0a3tweb00000000001"
    alb = next(n for n in d["nodes"] if n["kind"] == "alb")
    assert alb["spansAzs"] == 2
    e = next(e for e in d["edges"] if e["src"] == alb["nodeId"] and e["dst"] == WEB1)
    assert (e["kind"], e["via"], e["provenance"]) == ("targets", ["target_group"], "config")
    assert any(e["src"] == "internet" for e in d["edges"])
    assert d["truncated"] is False


async def test_diagram_costs_match_application_costs(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    w, shop, batch = await with_batch(client, login, owner_sql)
    for gid in (shop, batch):
        d = await get_diagram(client, w, gid)
        lines = {line["nodeId"]: line for line in (await app_costs(client, w, gid))["lines"]}
        for n in d["nodes"]:
            line = lines[n["nodeId"]]
            assert Decimal(n["allocatedUsd"]) == Decimal(line["allocatedUsd"]), n["nodeId"]
            assert Decimal(n["nodeCostUsd"]) == Decimal(line["nodeCostUsd"])
            assert (n["rule"], n["note"], n["source"]) == (
                line["rule"],
                line["note"],
                line["source"],
            )
        assert Decimal(d["totalUsd"]) == Decimal((await app_costs(client, w, gid))["costUsd"])
    assert Decimal((await get_diagram(client, w, shop))["totalUsd"]) == Decimal("121.22")


def not_drawn_from_lines(d: dict[str, Any], lines: list[dict[str, Any]]) -> Decimal:
    """The costs route's own lines for the members the diagram does not draw."""
    drawn = {n["nodeId"] for n in d["nodes"]}
    return sum(
        (Decimal(line["allocatedUsd"]) for line in lines if line["nodeId"] not in drawn),
        Decimal(0),
    )


def rounding_bound(lines: list[dict[str, Any]]) -> Decimal:
    """Half a micro-dollar per rounding: the total once, each line once, and each line's
    usage-type groups (``cost_routes.line_costs`` rounds those before multiplying)."""
    half = Decimal("0.0000005")
    return half * (1 + sum(1 + len(line["byGroup"]) for line in lines))


async def check_parts(client: AsyncClient, w: W, gid: str) -> dict[str, Any]:
    d = await get_diagram(client, w, gid)
    lines = (await app_costs(client, w, gid))["lines"]
    not_drawn = Decimal(d["notDrawnUsd"])
    assert not_drawn >= 0
    assert not_drawn == not_drawn_from_lines(d, lines)
    rounding = Decimal(d["roundingUsd"])
    assert drawn_sum(d) + not_drawn + rounding == Decimal(d["totalUsd"])
    assert abs(rounding) <= rounding_bound(lines)
    return d


async def test_not_drawn_is_what_is_left_out(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    """notDrawnUsd is the left-out members' own money, never a leftover of the total."""
    w = await workspace(client, login, owner_sql, "messy", messy_bill())
    for gid in users(owner_sql, w, NAT):
        await check_parts(client, w, gid)
    # An application with target groups: they carry no node of their own on the drawing.
    alb = next(n for n in account("messy").nodes if n.kind == "alb" and n.name == "web-alb")
    d = await check_parts(client, w, member_group(owner_sql, w, alb.node_id))
    assert not [n for n in d["nodes"] if n["kind"] == "target_group"]
    assert "not_drawn" in {c["key"] for c in d["couldntSee"]}


async def test_not_drawn_is_zero_when_everything_is_drawn(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    w, shop, batch = await with_batch(client, login, owner_sql)
    for gid in (shop, batch):
        d = await check_parts(client, w, gid)
        if "not_drawn" not in {c["key"] for c in d["couldntSee"]}:
            assert d["notDrawnUsd"] == "0.000000", gid


async def test_rounding_is_shown_not_hidden_in_not_drawn(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    """Hand-computed: two drawn nodes of $0.000003 at a 0.5 share. The costs route rounds each
    line to $0.000002 (half to even); the application's total is $0.000003. Nothing is left
    out, so notDrawnUsd is 0 and the difference is roundingUsd, -$0.000001."""
    w = await workspace(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    gid = member_group(owner_sql, w, WEB1)
    s = str(w.snapshot)
    two = [
        r[0]
        for r in owner_sql(
            "SELECT DISTINCT c.node_id FROM map_cost c JOIN map_membership m "
            "ON m.snapshot_id = c.snapshot_id AND m.node_id = c.node_id JOIN map_node n "
            "ON n.snapshot_id = c.snapshot_id AND n.node_id = c.node_id WHERE c.snapshot_id = %s "
            "AND c.bucket = 'node' AND m.group_id = %s AND m.role = 'member' "
            "AND n.kind = ANY(%s) ORDER BY 1 LIMIT 2",
            s,
            gid,
            ["ec2_instance", "rds_instance", "alb", "ebs_volume"],
        )
    ]
    assert len(two) == 2
    owner_sql(
        "DELETE FROM map_cost c WHERE c.snapshot_id = %s AND c.bucket = 'node' AND c.node_id IN "
        "(SELECT node_id FROM map_membership WHERE snapshot_id = %s AND group_id = %s) "
        "AND c.ctid NOT IN (SELECT min(ctid) FROM map_cost WHERE snapshot_id = %s "
        "AND bucket = 'node' AND node_id = ANY(%s) GROUP BY node_id)",
        s,
        s,
        gid,
        s,
        two,
    )
    owner_sql(
        "UPDATE map_cost SET cost_usd = 0.000003 WHERE snapshot_id = %s AND bucket = 'node' "
        "AND node_id = ANY(%s)",
        s,
        two,
    )
    owner_sql(
        "UPDATE map_membership SET share = 0.5 WHERE snapshot_id = %s AND group_id = %s "
        "AND node_id = ANY(%s)",
        s,
        gid,
        two,
    )
    d = await get_diagram(client, w, gid)
    assert d["totalUsd"] == "0.000003"
    assert [node(d, i)["allocatedUsd"] for i in two] == ["0.000002", "0.000002"]
    assert d["notDrawnUsd"] == "0.000000"
    assert d["roundingUsd"] == "-0.000001"
    assert d["totalUsd"] == (await app_costs(client, w, gid))["costUsd"]


async def test_not_tied_is_data_transfer_with_the_rest_itemised(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    """notTiedUsd is data transfer not tied to a resource only (ADR-023 A5); credits, tax and
    support are itemised beside it, as the costs route groups them, never folded in."""
    w = await workspace(client, login, owner_sql, "messy", messy_bill())
    entry = await listing(client, w)
    d = await get_diagram(client, w, users(owner_sql, w, NAT)[0])
    dt = sum((Decimal(r["costUsd"]) for r in entry["dataTransferNotTied"]), Decimal(0))
    assert Decimal(d["notTiedUsd"]) == dt and dt >= 0
    assert d["notTiedBreakdown"] == entry["notTied"]
    assert sum((Decimal(c["costUsd"]) for c in d["notTiedBreakdown"]), Decimal(0)) == sum(
        (Decimal(c["costUsd"]) for c in entry["notTied"]), Decimal(0)
    )
    assert any(Decimal(c["costUsd"]) < 0 for c in d["notTiedBreakdown"])  # credits stay visible


async def test_possible_use_has_no_money(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    w = await workspace(client, login, owner_sql, "messy", messy_bill())
    # The fixtures hold no self-admitting security group, so make one use "possible" (as the
    # group-routes test does).
    [(gid, nid)] = owner_sql(
        "UPDATE map_membership SET confidence = 'low' WHERE (snapshot_id, group_id, node_id) = "
        "(SELECT snapshot_id, group_id, node_id FROM map_membership WHERE snapshot_id = %s "
        "AND role = 'shared_use' ORDER BY node_id, group_id LIMIT 1) RETURNING group_id, node_id",
        str(w.snapshot),
    )
    d = await get_diagram(client, w, str(gid))
    n = node(d, nid)
    assert n["possible"] is True and n["role"] == "shared_use"
    assert n["allocatedUsd"] is None
    assert "possible_uses" in {c["key"] for c in d["couldntSee"]}


async def test_shared_nat_marked_shared_with_share_and_rule(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    w = await workspace(client, login, owner_sql, "messy", messy_bill())
    groups = users(owner_sql, w, NAT)
    assert len(groups) > 1
    shares = Decimal(0)
    for gid in groups:
        n = node(await get_diagram(client, w, gid), NAT)
        assert n["shared"] is True and n["rule"] and n["share"] is not None
        shares += Decimal(n["share"])
    assert shares <= 1
    # A resource only one application uses is not shared.
    web = next(n for n in account("messy").nodes if n.name == "web-1").node_id
    d = await get_diagram(client, w, member_group(owner_sql, w, web))
    assert node(d, web)["shared"] is False


async def test_diagram_pending_has_no_costs_on_new_topology(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    """Review Focus 3: a newer snapshot built but not costed is drawn without any money."""
    w = await workspace(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    t, c = uuid.UUID(w.tenant), uuid.UUID(w.connection)
    newer = await stored(t, c, "three_tier")
    assert await build.derive_snapshot(t, newer) == "built"
    # With bills present the build costs inline; take that run back, as if it were still queued.
    owner_sql("DELETE FROM map_cost WHERE snapshot_id = %s", str(newer))
    owner_sql(
        "UPDATE map_snapshot SET costed_at = NULL, cost_version = NULL WHERE id = %s", str(newer)
    )
    [(gid,)] = owner_sql(
        "SELECT group_id FROM map_membership WHERE snapshot_id = %s AND node_id = %s "
        "AND role = 'member'",
        str(newer),
        WEB1,
    )
    d = await get_diagram(client, w, str(gid))
    assert d["snapshotId"] == str(newer) and d["costState"] == "pending"
    assert all(d[k] is None for k in MONEY) and d["period"] is None and d["fx"] is None
    assert d["notTiedBreakdown"] == []
    assert all(n[k] is None for n in d["nodes"] for k in (*NODE_MONEY, "share", "rule", "source"))
    assert not {"costed_not_discovered", "data_transfer"} & {c["key"] for c in d["couldntSee"]}


async def test_diagram_before_costing_is_none_or_no_bills(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    w = await workspace(client, login, owner_sql, "three_tier", None)
    d = await get_diagram(client, w, member_group(owner_sql, w, WEB1))
    assert d["costState"] == (await listing(client, w))["state"]
    assert d["costState"] in ("no_bills", "pending")
    assert all(d[k] is None for k in MONEY)
    assert d["nodes"] and all(n["allocatedUsd"] is None for n in d["nodes"])


async def test_diagram_in_viewer_currency_fx_and_missing_rate(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    w = await workspace(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    gid = member_group(owner_sql, w, WEB1)
    # The viewer's own currency (PRD v2 CUR AC3), whatever the workspace pays in.
    assert (await client.patch("/v1/me", json={"currency": "GBP"}, headers=w.headers)).is_success
    staff = str(owner_sql("SELECT id FROM app_user ORDER BY created_at LIMIT 1")[0][0])
    days = [date(2026, 11, 1) + timedelta(days=i) for i in range(29)]
    ids = gbp_rates(owner_sql, staff, dict.fromkeys(days, 0.79))
    try:
        d = await get_diagram(client, w, gid)
        assert d["fx"]["currency"] == "GBP" and d["fxMissing"] is False
        assert Decimal(d["fx"]["rate"]) == Decimal("0.79")
        assert d["fx"] == (await listing(client, w))["fx"]
        assert Decimal(d["totalUsd"]) > 0  # amounts stay USD; the web converts
        owner_sql("DELETE FROM fx_rate WHERE id = ANY(%s::uuid[])", ids)
        ids = gbp_rates(owner_sql, staff, {days[0]: 0.79})  # carried five days at most
        d = await get_diagram(client, w, gid)
        assert d["fx"] is None and d["fxMissing"] is True
    finally:
        owner_sql("DELETE FROM fx_rate WHERE id = ANY(%s::uuid[])", ids)


async def test_diagram_icons_follow_setting(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    w = await workspace(client, login, owner_sql, "serverless", None)
    lam = next(n for n in account("serverless").nodes if n.kind == "lambda").node_id
    gid = member_group(owner_sql, w, lam)
    assert get_settings().costmap_aws_icons is True  # founder S4-F3: on during the beta
    d = await get_diagram(client, w, gid)
    assert (d["icons"], d["iconSet"]) == ("aws", "2026-07-31")
    monkeypatch.setattr(get_settings(), "costmap_aws_icons", False)
    d = await get_diagram(client, w, gid)
    assert (d["icons"], d["iconSet"]) == ("neutral", "2026-07-31")


async def test_labels_never_arns(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    for name, b in (("messy", messy_bill()), ("serverless", None)):
        w = await workspace(client, login, owner_sql, name, b)
        [(gid,)] = owner_sql(
            "SELECT group_id FROM map_membership WHERE snapshot_id = %s ORDER BY node_id LIMIT 1",
            str(w.snapshot),
        )
        d = await get_diagram(client, w, str(gid))
        for n in d["nodes"]:
            assert "arn:" not in n["label"] and "arn:" not in n["shortId"]
        for b_ in d["boxes"]:
            assert "arn:" not in b_["label"]
        # Node ids may embed an ARN (the stage 2 id scheme); nothing else does.
        rest = {k: v for k, v in d.items() if k not in ("edges", "boxes")}
        assert "arn:" not in json.dumps(without_node_ids(rest))


async def test_truncated_over_max_members(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    w = await workspace(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    gid = member_group(owner_sql, w, WEB1)
    monkeypatch.setattr(diagram_routes, "MAX_MEMBERS", 3)
    d = await get_diagram(client, w, gid)
    assert d["truncated"] is True and len(d["nodes"]) <= 3
    await check_parts(client, w, gid)  # the members past the cap are in notDrawnUsd
    assert "not_drawn" in {c["key"] for c in d["couldntSee"]}


@pytest.mark.parametrize("name", ["three_tier", "serverless", "messy"])
async def test_couldnt_see_on_every_diagram(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, name: str
) -> None:
    """AC7: every diagram has a non-empty list, with and without costs."""
    bills = {"three_tier": bill(three_tier_resources()), "messy": messy_bill(), "serverless": None}
    for b in (bills[name], None) if bills[name] is not None else (None,):
        w = await workspace(client, login, owner_sql, name, b)
        rows = owner_sql(
            "SELECT DISTINCT group_id FROM map_membership WHERE snapshot_id = %s",
            str(w.snapshot),
        )
        assert rows
        for (gid,) in rows:
            d = await get_diagram(client, w, str(gid))
            keys = [c["key"] for c in d["couldntSee"]]
            assert keys and "traffic" in keys, (name, gid)


async def test_cross_tenant_diagram_404(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    w = await workspace(client, login, owner_sql, "three_tier", None)
    gid = member_group(owner_sql, w, WEB1)
    tenant_b, _, headers_b = await connected(client, login, owner_sql)
    r = await client.get(
        f"/v1/tenants/{tenant_b}/map/applications/{gid}/diagram", headers=headers_b
    )
    assert r.status_code == 404
    r = await client.get(f"{w.base}/applications/{gid}/diagram", headers=headers_b)
    assert r.status_code == 404
    r = await client.get(f"{w.base}/applications/{uuid.uuid4()}/diagram", headers=w.headers)
    assert r.status_code == 404


@pytest.mark.usefixtures("gcp")
async def test_viewer_can_read_invite_session_cannot(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, request: pytest.FixtureRequest
) -> None:
    w = await workspace(client, login, owner_sql, "three_tier", None)
    gid = member_group(owner_sql, w, WEB1)
    viewer = await as_role(client, login, owner_sql, w.tenant, "viewer")
    assert (await get_diagram(client, w, gid, headers=viewer))["nodes"]
    box = request.getfixturevalue("outbox")
    to = admin_email()
    assert (await send(client, w.tenant, w.headers, to, "gcp")).status_code == 201
    link = link_token(box, to)
    session, _ = await opened(client, box, to)
    raw = session["Authorization"].split(" ", 1)[1]
    for headers in (
        session,
        {"Authorization": f"Bearer {raw}"},
        {"Authorization": f"Bearer {link}"},
    ):
        r = await client.get(f"{w.base}/applications/{gid}/diagram", headers=headers)
        assert r.status_code in (401, 403)


async def test_diagram_routes_make_no_aws_calls(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    import boto3
    import boto3.session

    def refuse(*_: Any, **__: Any) -> None:
        raise AssertionError("the diagram route built a boto3 client")

    w = await workspace(client, login, owner_sql, "messy", messy_bill())
    monkeypatch.setattr(boto3, "client", refuse)
    monkeypatch.setattr(boto3.session.Session, "client", refuse)
    monkeypatch.setattr(boto3, "Session", refuse)
    for gid in users(owner_sql, w, NAT):
        await get_diagram(client, w, gid)


async def test_captures_written(client: AsyncClient, login, owner_sql, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    w, shop, _ = await with_batch(client, login, owner_sql)
    aws = await get_diagram(client, w, shop)
    monkeypatch.setattr(get_settings(), "costmap_aws_icons", False)
    neutral = await get_diagram(client, w, shop)
    kinds = {
        "nodeKinds": sorted((MEMBER_KINDS | INFRA_KINDS) - diagram.NOT_DRAWN),
        "boxKinds": sorted(diagram.BoxKind.__args__),  # type: ignore[attr-defined]
        "iconSet": aws["iconSet"],
    }
    ids: dict[str, str] = {}
    WEB_FIXTURES.mkdir(parents=True, exist_ok=True)
    for name, value in (
        ("costmap-diagram.json", aws),
        ("costmap-diagram-neutral.json", neutral),
        ("costmap-diagram-kinds.json", kinds),
    ):
        path = WEB_FIXTURES / name
        path.write_text(
            json.dumps(stable(value, ids), indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        assert json.loads(path.read_text(encoding="utf-8"))
    assert set(kinds["nodeKinds"]) >= {n["kind"] for n in aws["nodes"]}


def _shape(d: diagram.Drawing) -> tuple[Any, ...]:
    """A drawing without edge evidence (it names the snapshot)."""
    return (
        d.boxes,
        d.placed,
        d.not_drawn,
        tuple((e.src, e.dst, e.kind, e.provenance, e.confidence, e.via) for e in d.edges),
    )


@pytest.mark.parametrize("name", ["three_tier", "serverless", "messy"])
async def test_diagram_reads_only_the_applications_neighbourhood(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, name: str
) -> None:
    """The route loads the members, what is one hop from them and their subnets and VPCs, not
    the whole snapshot, and draws exactly what a draw over the whole snapshot draws."""
    bills = {"three_tier": bill(three_tier_resources()), "messy": messy_bill(), "serverless": None}
    w = await workspace(client, login, owner_sql, name, bills[name])
    [(total,)] = owner_sql("SELECT count(*) FROM map_node WHERE snapshot_id = %s", str(w.snapshot))
    acct = account(name)
    g = graph.derive(acct.nodes, str(w.snapshot), acct.coverage)
    everything = [*acct.nodes, *g.synthetic]
    real = diagram.draw
    seen: list[tuple[int, diagram.Drawing]] = []

    def spy(nodes: Any, types: Any, edges: Any, ids: Any, *, snapshot_id: str = "") -> Any:
        got = real(nodes, types, edges, ids, snapshot_id=snapshot_id)
        full = real(everything, g.subnet_types, g.edges, ids, snapshot_id=snapshot_id)
        assert _shape(got) == _shape(full)
        seen.append((len(nodes), got))
        return got

    monkeypatch.setattr(diagram, "draw", spy)
    groups = owner_sql(
        "SELECT DISTINCT group_id FROM map_membership WHERE snapshot_id = %s", str(w.snapshot)
    )
    for (gid,) in groups:
        await get_diagram(client, w, str(gid))
    assert len(seen) == len(groups)
    assert min(n for n, _ in seen) < int(total)


async def test_dangling_edge_is_dropped(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    w = await workspace(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    owner_sql(
        "INSERT INTO map_edge (tenant_id, snapshot_id, src, dst, kind, provenance, evidence, "
        "confidence) VALUES (%s, %s, %s, %s, 'uses', 'inferred', 'test', 'medium'), "
        "(%s, %s, %s, %s, 'uses', 'inferred', 'test', 'medium')",
        w.tenant,
        str(w.snapshot),
        WEB1,
        "ghost-node",
        w.tenant,
        str(w.snapshot),
        "ghost-node",
        WEB1,
    )
    d = await get_diagram(client, w, member_group(owner_sql, w, WEB1))
    assert not [e for e in d["edges"] if "ghost-node" in (e["src"], e["dst"])]


async def test_kinds_and_possible_uses_from_every_member(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """Past the drawing cap the list still knows every member's kind and every possible use."""
    w = await workspace(client, login, owner_sql, "messy", messy_bill())
    owner_sql(
        "UPDATE map_membership SET confidence = 'low' WHERE (snapshot_id, group_id, node_id) IN "
        "(SELECT snapshot_id, group_id, node_id FROM map_membership WHERE snapshot_id = %s "
        "AND role = 'shared_use')",
        str(w.snapshot),
    )
    groups = [
        str(r[0])
        for r in owner_sql(
            "SELECT DISTINCT group_id FROM map_membership WHERE snapshot_id = %s ORDER BY 1",
            str(w.snapshot),
        )
    ]
    full = {gid: await get_diagram(client, w, gid) for gid in groups}
    monkeypatch.setattr(diagram_routes, "MAX_MEMBERS", 1)
    keys_differ = False
    for gid in groups:
        capped = await get_diagram(client, w, gid)
        want = [(c["key"], c["detail"]) for c in full[gid]["couldntSee"] if c["key"] != "not_drawn"]
        got = [(c["key"], c["detail"]) for c in capped["couldntSee"] if c["key"] != "not_drawn"]
        assert got == want, gid
        # A possible use is a shared use, so it sorts after the one member drawn.
        past_cap = "possible_uses" in {c["key"] for c in capped["couldntSee"]}
        keys_differ = keys_differ or (past_cap and not any(n["possible"] for n in capped["nodes"]))
    assert keys_differ  # the test reaches a line only members past the cap give


async def test_edges_capped(client: AsyncClient, login, owner_sql, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    w = await workspace(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    gid = member_group(owner_sql, w, WEB1)
    assert len((await get_diagram(client, w, gid))["edges"]) > 1
    monkeypatch.setattr(diagram_routes, "MAX_EDGES", 1)
    d = await get_diagram(client, w, gid)
    assert len(d["edges"]) == 1 and d["truncated"] is True
