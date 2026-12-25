"""Cost routes (cost map stage 3 Task 8; ADR-023 sections 4, 5 and 9).

Each test stores a fixture account as a snapshot of a real connection, builds it, stores a bill
made by ``tools/cur-fixture`` through ingestion's own ``service._store`` and costs it (as in
``test_costmap_costs``), then works through the HTTP routes as the workspace's people would.
Roles (S20), another workspace (S18), unknown fields (S19), stale versions (S21) and
connect-invite sessions are refused. The fixture bills November 2026, so the cost period is
1-29 Nov. Rows a test writes to shared tables (``fx_rate``) are deleted in ``finally``. The last
test writes the response captures the web types are checked against.
"""

from __future__ import annotations

import ast
import json
import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from costmap_accounts import ACCOUNT, REGION, account
from costmap_bills import Bill, bill, res, three_tier_resources
from httpx import AsyncClient
from test_connect_invites import admin_email, gcp, link_token, opened, outbox, send  # noqa: F401
from test_costmap_build import stored
from test_costmap_costs import messy_bill, store_bill
from test_costmap_group_routes import WEB_FIXTURES, stable
from test_costmap_routes import as_role
from test_costmap_split_data import EXPORT_ARN, billing  # noqa: F401
from test_digest import gbp_rates
from test_ingestion import connected

from cloudoptics.costmap import build, costs
from cloudoptics.platform.settings import get_settings

P = f"{ACCOUNT}:{REGION}:"
NAT = P + "nat-0c0m000000000001"  # messy: four applications use it
WEB1 = P + "i-0a3tweb00000000001"  # three_tier
VOL1 = P + "vol-0a3tweb0000000001"
COSTMAP = Path(__file__).resolve().parents[1] / "src" / "cloudoptics" / "costmap"
CHANGED = "This split changed. Reload to see the latest."


@dataclass
class W:
    tenant: str
    connection: str
    headers: dict[str, str]
    snapshot: uuid.UUID

    @property
    def base(self) -> str:
        return f"/v1/tenants/{self.tenant}/map"


async def workspace(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, name: str, b: Bill | None
) -> W:
    """A connection with the map on, a built snapshot of fixture account ``name`` and, with a
    bill, its costs; an admin's headers; display currency USD."""
    tenant, connection, headers = await connected(client, login, owner_sql)
    [(acct,)] = owner_sql(
        "SELECT provider_account_id FROM cloud_connection WHERE id = %s", connection
    )
    owner_sql("UPDATE cloud_connection SET map_access = 'on' WHERE id = %s", connection)
    owner_sql("UPDATE tenant SET display_currency = 'USD' WHERE id = %s", tenant)
    owner_sql(
        "INSERT INTO cloud_account (id, tenant_id, connection_id, provider_account_id, "
        "account_type) VALUES (gen_random_uuid(), %s, %s, %s, 'standalone')",
        tenant,
        connection,
        str(acct),
    )
    t, c = uuid.UUID(tenant), uuid.UUID(connection)
    snap = await stored(t, c, name)
    assert await build.derive_snapshot(t, snap) == "built"
    if b is not None:
        await store_bill(t, c, b)
        assert await costs.compute_costs(t, c) == "costed"
    return W(tenant, connection, headers, snap)


def usd_shown(amount: str) -> dict[str, object]:
    """A USD reader's amount as the cost routes send it (``fx.shown.ShownMoney``)."""
    return {
        "amount": amount,
        "currency": "USD",
        "kind": "days",
        "estimated": False,
        "rate": None,
        "rateDate": None,
        "basis": None,
        "noRate": False,
    }


async def listing(client: AsyncClient, w: W, headers: dict[str, str] | None = None) -> Any:
    r = await client.get(f"{w.base}/costs", headers=headers or w.headers)
    assert r.status_code == 200, r.text
    [entry] = r.json()
    assert entry["connectionId"] == w.connection
    return entry


async def app_costs(client: AsyncClient, w: W, gid: str) -> Any:
    r = await client.get(f"{w.base}/applications/{gid}/costs", headers=w.headers)
    assert r.status_code == 200, r.text
    return r.json()


def member_group(owner_sql, w: W, node: str) -> str:  # type: ignore[no-untyped-def]
    [(gid,)] = owner_sql(
        "SELECT group_id FROM map_membership WHERE snapshot_id = %s AND node_id = %s "
        "AND role = 'member'",
        str(w.snapshot),
        node,
    )
    return str(gid)


def users(owner_sql, w: W, node: str) -> list[str]:  # type: ignore[no-untyped-def]
    rows = owner_sql(
        "SELECT m.group_id FROM map_membership m JOIN map_group g ON g.id = m.group_id "
        "WHERE m.snapshot_id = %s AND m.node_id = %s AND ((m.role = 'shared_use' "
        "AND m.confidence IS DISTINCT FROM 'low') OR (m.role = 'member' "
        "AND g.signal <> 'shared')) ORDER BY 1",
        str(w.snapshot),
        node,
    )
    return [str(r[0]) for r in rows]


def without_node_ids(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: without_node_ids(v) for k, v in value.items() if k != "nodeId"}
    if isinstance(value, list):
        return [without_node_ids(v) for v in value]
    return value


def split_path(w: W, node: str) -> str:
    return f"{w.base}/splits/{w.connection}/{node}"


def total_of(entry: dict[str, Any]) -> Decimal:
    parts = (
        [Decimal(a["costUsd"]) for a in entry["applications"]]
        + [Decimal(s["costUsd"]) for s in entry["shared"]]
        + [Decimal(entry["notInApplicationUsd"])]
        + [Decimal(d["costUsd"]) for d in entry["dataTransferNotTied"]]
        + [Decimal(n["costUsd"]) for n in entry["notTied"]]
        + [Decimal(entry["costedNotDiscovered"]["totalUsd"])]
    )
    return sum(parts, Decimal(0))


def assert_reconciles(entry: dict[str, Any]) -> None:
    total = Decimal(entry["totalUsd"])
    assert abs(total_of(entry) - total) <= max(Decimal("0.01") * abs(total), Decimal("0.01"))


# --- GET /map/costs ---------------------------------------------------------------------------


async def test_costs_list_per_connection_with_buckets_that_reconcile(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    w = await workspace(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    entry = await listing(client, w)
    assert entry["state"] == "ready" and entry["snapshotId"] == str(w.snapshot)
    assert entry["period"] == {"start": "2026-11-01", "through": "2026-11-29", "days": 29}
    [(daily,)] = owner_sql(
        "SELECT sum(effective_cost_usd) FROM cost_daily WHERE connection_id = %s "
        "AND usage_date BETWEEN '2026-11-01' AND '2026-11-29'",
        w.connection,
    )
    assert Decimal(entry["totalUsd"]) == daily  # the Overview's total
    assert entry["reconciled"] is True
    assert_reconciles(entry)
    assert entry["fx"] == {
        "currency": "USD",
        "rate": "1",
        "estimated": False,
        "basis": "official",
        "standIn": False,
    }
    assert entry["fxMissing"] is False
    assert entry["applications"] and entry["dataTransferNotTied"]
    assert {d["region"] for d in entry["dataTransferNotTied"]} == {REGION}
    assert entry["split"]["state"] == "off"
    assert entry["joinStats"]["byRule"]["arn"] > 0
    assert "arn:" not in json.dumps({k: v for k, v in entry.items() if k != "costedNotDiscovered"})


async def test_application_totals_hand_computed_three_tier_with_alb_and_nat(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    """Review of #148: the 1% reconciliation holds by construction (every bucket is derived
    from the same bill), so it proves nothing about attribution. This checks attribution by
    hand. The three-tier bill (``costmap_bills.three_tier_resources``), USD a day, 29 days:

    - web-1 1.00 + its data transfer 0.03, web-2 1.00, vol-1 0.25, vol-2 0.25;
    - NAT gateway A 1.08 hours + 0.50 bytes = 1.58 (billed on its ARN);
    - ALB 0.54 hours + 0.20 LCU = 0.74; RDS 1.60; S3 bucket 0.10 + prefix 0.05 = 0.15;
    - data transfer without a resource id 0.40; an instance the map doesn't know 2.00;
    - the fixture's Activate credit -2.00 (no resource).

    A person moves web-2 and vol-2 into their own application "Batch". The ALB (no request
    counts: no resource role) and the RDS database (a medium-confidence use by Batch) are then
    split evenly between shop-prod and Batch; NAT gateway A stays shop-prod's own.
    """
    w = await workspace(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    r = await client.post(
        f"{w.base}/applications",
        headers=w.headers,
        json={
            "connectionId": w.connection,
            "name": "Batch",
            "nodeIds": [P + "i-0a3tweb00000000002", P + "vol-0a3tweb0000000002"],
        },
    )
    assert r.status_code == 201, r.text
    batch = r.json()["id"]
    shop = member_group(owner_sql, w, WEB1)
    days = Decimal(29)
    alb, rds = Decimal("0.74") * days, Decimal("1.60") * days  # 21.46, 46.40
    expected_shop = (
        (Decimal("1.03") + Decimal("0.25") + Decimal("1.58") + Decimal("0.15")) * days
        + alb / 2
        + rds / 2
    )
    expected_batch = (Decimal("1.00") + Decimal("0.25")) * days + alb / 2 + rds / 2
    assert (expected_shop, expected_batch) == (Decimal("121.22"), Decimal("70.18"))

    entry = await listing(client, w)
    apps = {a["groupId"]: a for a in entry["applications"]}
    assert set(apps) == {shop, batch}
    assert Decimal(apps[shop]["costUsd"]) == expected_shop
    assert Decimal(apps[batch]["costUsd"]) == expected_batch
    # The part each gets from resources split by a rule (ALB and RDS halves).
    assert Decimal(apps[shop]["sharedInUsd"]) == alb / 2 + rds / 2
    assert Decimal(apps[batch]["sharedInUsd"]) == alb / 2 + rds / 2
    assert [Decimal(s["costUsd"]) for s in entry["shared"]] in ([], [Decimal(0)])
    assert Decimal(entry["notInApplicationUsd"]) == 0
    assert entry["dataTransferNotTied"] == [
        {
            "accountId": ACCOUNT,
            "region": REGION,
            "costUsd": str(Decimal("11.600000")),
            "costShown": usd_shown("11.60"),
        }
    ]
    assert entry["notTied"] == [
        {"category": "Credit", "costUsd": "-58.000000", "costShown": usd_shown("-58.00")}
    ]
    # A USD reader's figures, rounded once and shared out so the rows add up to the total.
    assert entry["totalShown"] == usd_shown("203.00")
    assert sum(Decimal(p["shown"]["amount"]) for p in entry["summary"]) == Decimal("203.00")
    assert Decimal(entry["costedNotDiscovered"]["totalUsd"]) == Decimal("2.00") * days
    # The response's parts add up to its total exactly, not just within 1%.
    assert total_of(entry) == Decimal(entry["totalUsd"]) == Decimal("203.000000")
    # The same figures per line on the application screen.
    lines = {line["nodeId"]: line for line in (await app_costs(client, w, batch))["lines"]}
    alb_line = next(line for line in lines.values() if line["kind"] == "alb")
    assert (alb_line["rule"], Decimal(alb_line["share"])) == ("even_fallback", Decimal("0.5"))
    assert Decimal(alb_line["allocatedUsd"]) == alb / 2
    nat = next(
        line
        for line in (await app_costs(client, w, shop))["lines"]
        if line["nodeId"] == P + "nat-0a3t00000000000a"
    )
    assert (nat["rule"], Decimal(nat["allocatedUsd"])) == ("own", Decimal("1.58") * days)


async def test_a_membership_without_a_share_counts_nothing(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    """Fail safe (review of #148): a membership whose share is not stored yet counts as 0,
    never 1, so a node with several applications is never counted once per application."""
    w = await workspace(client, login, owner_sql, "messy", messy_bill())
    before = await listing(client, w)
    owner_sql(
        "UPDATE map_membership SET share = NULL WHERE snapshot_id = %s AND node_id = %s",
        str(w.snapshot),
        NAT,
    )
    after = await listing(client, w)

    def claimed(entry: dict[str, Any]) -> Decimal:
        return sum(
            (Decimal(a["costUsd"]) for a in entry["applications"] + entry["shared"]), Decimal(0)
        )

    [(nat_cost,)] = owner_sql(
        "SELECT sum(cost_usd) FROM map_cost WHERE snapshot_id = %s AND node_id = %s",
        str(w.snapshot),
        NAT,
    )
    assert nat_cost > 0
    assert claimed(after) == claimed(before) - nat_cost
    gid = users(owner_sql, w, NAT)[0]
    [line] = [x for x in (await app_costs(client, w, gid))["lines"] if x["nodeId"] == NAT]
    assert line["share"] is None and Decimal(line["allocatedUsd"]) == 0


async def test_costs_pending_while_new_snapshot_uncosted(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    w = await workspace(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    await stored(uuid.UUID(w.tenant), uuid.UUID(w.connection), "three_tier")  # not built
    entry = await listing(client, w)
    assert entry["state"] == "pending" and entry["snapshotId"] == str(w.snapshot)
    assert Decimal(entry["totalUsd"]) > 0  # the last costed figures stay on screen


async def test_costs_no_bills_state(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    w = await workspace(client, login, owner_sql, "three_tier", None)
    entry = await listing(client, w)
    assert (entry["state"], entry["snapshotId"], entry["totalUsd"]) == ("no_bills", None, None)
    assert entry["applications"] == []


async def test_costs_none_before_any_map(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    tenant, connection, headers = await connected(client, login, owner_sql)
    owner_sql("UPDATE cloud_connection SET map_access = 'on' WHERE id = %s", connection)
    r = await client.get(f"/v1/tenants/{tenant}/map/costs", headers=headers)
    assert [(e["state"], e["snapshotId"]) for e in r.json()] == [("none", None)]


def by_day(owner_sql, w: W) -> dict[date, Decimal]:  # type: ignore[no-untyped-def]
    return {
        d: Decimal(str(c))
        for d, c in owner_sql(
            "SELECT usage_date, sum(effective_cost_usd) FROM cost_daily WHERE connection_id = %s "
            "AND usage_date BETWEEN '2026-11-01' AND '2026-11-29' GROUP BY 1",
            w.connection,
        )
    }


async def test_cur_ac3_costs_in_viewer_currency_with_weighted_rate(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    w = await workspace(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    # The viewer's own currency (PRD v2 CUR AC3), whatever the workspace pays in.
    assert (await client.patch("/v1/me", json={"currency": "GBP"}, headers=w.headers)).is_success
    staff = owner_sql("SELECT id FROM app_user ORDER BY created_at LIMIT 1")[0][0]
    rates = {date(2026, 11, 1) + timedelta(days=i): (1.8 if i == 14 else 1.5) for i in range(29)}
    ids = gbp_rates(owner_sql, str(staff), rates)
    try:
        entry = await listing(client, w)
        spend = by_day(owner_sql, w)
        expected = sum((spend[d] * Decimal(str(rates[d])) for d in spend), Decimal(0)) / sum(
            spend.values(), Decimal(0)
        )
        assert entry["fx"]["currency"] == "GBP" and entry["fxMissing"] is False
        assert Decimal(entry["fx"]["rate"]) == expected.quantize(Decimal("0.000001"))
        assert Decimal("1.5") < Decimal(entry["fx"]["rate"]) < Decimal("1.8")
        # Back on USD, the same screen is in USD: the choice is the viewer's, not the workspace's.
        assert (
            await client.patch("/v1/me", json={"currency": "USD"}, headers=w.headers)
        ).is_success
        assert (await listing(client, w))["fx"]["currency"] == "USD"
    finally:
        owner_sql("DELETE FROM fx_rate WHERE id = ANY(%s::uuid[])", ids)


async def test_costs_in_usd_when_a_day_has_no_rate(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    """Review Focus 5: one day with spend and no usable rate shows the whole period in USD."""
    w = await workspace(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    assert (await client.patch("/v1/me", json={"currency": "GBP"}, headers=w.headers)).is_success
    staff = owner_sql("SELECT id FROM app_user ORDER BY created_at LIMIT 1")[0][0]
    ids = gbp_rates(owner_sql, str(staff), {date(2026, 11, 1): 1.5})  # carried 5 days at most
    try:
        entry = await listing(client, w)
        assert entry["fx"] is None and entry["fxMissing"] is True
        assert Decimal(entry["totalUsd"]) > 0
        assert_reconciles(entry)
    finally:
        owner_sql("DELETE FROM fx_rate WHERE id = ANY(%s::uuid[])", ids)


async def test_costed_not_discovered_top_50_and_large_flag(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    extra = [
        res(
            f"gone{i}", "AmazonEC2", "USE1-BoxUsage:t3.nano", f"i-0gonebulk{i:09d}", 0.01 + i / 1000
        )
        for i in range(60)
    ]
    extra.append(res("big", "AmazonRDS", "USE1-InstanceUsage:db.r6g.large", "db-BIGGONE", 5))
    w = await workspace(
        client, login, owner_sql, "three_tier", bill([*three_tier_resources(), *extra])
    )
    nd = (await listing(client, w))["costedNotDiscovered"]
    assert nd["count"] >= 62 and len(nd["top"]) == 50
    costs_ = [Decimal(t["costUsd"]) for t in nd["top"]]
    assert costs_ == sorted(costs_, reverse=True)
    first = nd["top"][0]
    assert (first["resourceId"], first["service"], first["large"]) == (
        "db-BIGGONE",
        "AmazonRDS",
        True,
    )
    assert Decimal(first["costUsd"]) == Decimal(5 * 29)
    assert not any(t["large"] for t in nd["top"][1:])
    by_service = {s["service"]: s for s in nd["byService"]}
    assert by_service["AmazonEC2"]["count"] >= 61
    assert sum(Decimal(s["costUsd"]) for s in nd["byService"]) == Decimal(nd["totalUsd"])


def test_fargate_label_rebuilt_from_the_cluster() -> None:
    from cloudoptics.costmap.cost_routes import _label

    arn = f"arn:aws:ecs:{REGION}:{ACCOUNT}:cluster/shop"
    assert _label("AmazonECS", arn, costs.SERVICE_UNKNOWN) == (
        "Fargate tasks in cluster shop (service unknown)"
    )
    assert _label("AmazonEC2", "i-0abc", None) == "i-0abc"
    assert _label("AWSDataTransfer", None, None) == "AWSDataTransfer"


# --- GET /map/applications/{g}/costs ------------------------------------------------------------


async def test_application_costs_lines_shares_rules_and_ebs_children(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    w = await workspace(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    gid = member_group(owner_sql, w, WEB1)
    got = await app_costs(client, w, gid)
    assert got["snapshotId"] == str(w.snapshot) and got["truncated"] is False
    assert got["period"]["days"] == 29
    [web] = [line for line in got["lines"] if line["nodeId"] == WEB1]
    assert web["kind"] == "ec2_instance" and web["role"] == "member"
    assert web["rule"] in {"own", "even", "unallocated"} and web["note"]
    assert Decimal(web["allocatedUsd"]) == (
        Decimal(web["nodeCostUsd"]) * Decimal(web["share"])
    ).quantize(Decimal("0.000001"))
    assert Decimal(web["byGroup"]["data_transfer"]) == Decimal("0.03") * 29
    # The EBS roll-up under its instance (display only).
    [child] = [c for c in web["children"] if c["nodeId"] == VOL1]
    assert child["kind"] == "ebs_volume" and Decimal(child["costUsd"]) == Decimal("0.25") * 29
    assert Decimal(got["costUsd"]) == sum(Decimal(line["allocatedUsd"]) for line in got["lines"])
    # Node ids are the map's ids (an ARN-based one for some kinds, as in stage 2); every other
    # field carries names and short ids only (S13).
    text_ = json.dumps(without_node_ids(got))
    assert "arn:" not in text_, text_[text_.find("arn:") - 300 : text_.find("arn:") + 80]


async def test_a_zero_cost_usage_group_shows_no_line(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    """#159 keeps free-tier rows (cost 0, list cost > 0) in map_cost for the price check;
    the application screen still shows only spend, as before #159."""
    w = await workspace(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    gid = member_group(owner_sql, w, WEB1)
    owner_sql(
        "UPDATE map_cost SET cost_usd = 0, list_cost_usd = 7.3 WHERE snapshot_id = %s "
        "AND node_id = %s AND usage_type_group = 'data_transfer'",
        w.snapshot,
        WEB1,
    )
    got = await app_costs(client, w, gid)
    [web] = [line for line in got["lines"] if line["nodeId"] == WEB1]
    assert "data_transfer" not in web["byGroup"]
    assert Decimal(web["nodeCostUsd"]) == sum(Decimal(v) for v in web["byGroup"].values())


async def test_could_not_split_lines_when_split_off(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    w = await workspace(client, login, owner_sql, "messy", messy_bill())
    ecs = next(n for n in account("messy").nodes if n.kind == "ecs_service").node_id
    got = await app_costs(client, w, member_group(owner_sql, w, ecs))
    assert (
        "Container cost per service: could not split (split cost data is off)"
        in (got["couldNotSplit"])
    )
    nat_group = member_group(owner_sql, w, NAT)
    nat_lines = (await app_costs(client, w, nat_group))["couldNotSplit"]
    assert any(
        line.endswith(": traffic split is an estimate (no AWS cost allocation policy)")
        for line in nat_lines
    )


async def test_rejected_group_cost_counts_as_not_in_application(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    w = await workspace(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    before = await listing(client, w)
    gid = member_group(owner_sql, w, WEB1)
    [(version,)] = owner_sql("SELECT version FROM map_group WHERE id = %s", gid)
    r = await client.post(
        f"{w.base}/applications/{gid}/reject", headers=w.headers, json={"version": version}
    )
    assert r.status_code == 200, r.text
    after = await listing(client, w)
    assert gid in {a["groupId"] for a in before["applications"]}
    assert gid not in {a["groupId"] for a in after["applications"]}
    assert Decimal(after["notInApplicationUsd"]) > Decimal(before["notInApplicationUsd"])
    assert_reconciles(after)


# --- PUT /map/splits/{connection}/{node} --------------------------------------------------------


async def put(client: AsyncClient, w: W, node: str, body: dict[str, Any], headers=None) -> Any:  # type: ignore[no-untyped-def]
    return await client.put(split_path(w, node), headers=headers or w.headers, json=body)


def custom(groups: list[str], first: str = "0.7") -> dict[str, Any]:
    rest = (Decimal(1) - Decimal(first)) / (len(groups) - 1)
    shares = [{"groupId": groups[0], "share": first}] + [
        {"groupId": g, "share": str(rest.quantize(Decimal("0.00001")))} for g in groups[1:]
    ]
    return {"version": 0, "mode": "custom", "shares": shares}


async def test_override_custom_then_rule(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    w = await workspace(client, login, owner_sql, "messy", messy_bill())
    groups = users(owner_sql, w, NAT)
    assert len(groups) == 4
    r = await put(client, w, NAT, custom(groups))
    assert r.status_code == 200, r.text
    saved = r.json()
    assert (saved["nodeId"], saved["version"], saved["mode"]) == (NAT, 1, "custom")
    got = {s["groupId"]: s for s in saved["shares"]}
    assert Decimal(got[groups[0]]["share"]) == Decimal("0.7") and got[groups[0]]["rule"] == "custom"
    assert sum(Decimal(s["share"]) for s in saved["shares"]) == 1
    line = [
        line for line in (await app_costs(client, w, groups[0]))["lines"] if line["nodeId"] == NAT
    ]
    assert line and line[0]["rule"] == "custom" and line[0]["note"] == "set by your team"
    r = await put(client, w, NAT, {"version": 1, "mode": "rule"})
    assert r.status_code == 200, r.text
    # The row is kept with mode 'rule' and a new version, so the counter never restarts.
    assert (r.json()["version"], r.json()["mode"]) == (2, "rule")
    assert {s["rule"] for s in r.json()["shares"]} & {"custom"} == set()
    assert owner_sql(
        "SELECT mode, version FROM map_split_override WHERE connection_id = %s AND node_id = %s",
        w.connection,
        NAT,
    ) == [("rule", 2)]
    line = [
        line for line in (await app_costs(client, w, groups[0]))["lines"] if line["nodeId"] == NAT
    ]
    assert line[0]["rule"] != "custom" and line[0]["overrideVersion"] == 2
    assert_reconciles(await listing(client, w))


async def test_reset_then_new_split_rejects_a_stale_save(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    """Review of #149: "Use the default rule" deleted the row, so the next custom split
    restarted at version 1 and a save made against the first version 1 overwrote it."""
    w = await workspace(client, login, owner_sql, "messy", messy_bill())
    groups = users(owner_sql, w, NAT)
    assert (await put(client, w, NAT, custom(groups))).json()["version"] == 1
    # Tab B read version 1 and is still open. Tab A resets, then sets a new split.
    assert (await put(client, w, NAT, {"version": 1, "mode": "rule"})).json()["version"] == 2
    r = await put(client, w, NAT, {**custom(groups, "0.4"), "version": 2})
    assert r.json()["version"] == 3
    # Tab B saves against version 1: refused, A's split stays.
    stale = await put(client, w, NAT, {**custom(groups, "0.1"), "version": 1})
    assert stale.status_code == 409 and stale.json()["title"] == CHANGED
    line = [
        line for line in (await app_costs(client, w, groups[0]))["lines"] if line["nodeId"] == NAT
    ]
    assert line[0]["rule"] == "custom" and line[0]["overrideVersion"] == 3


async def with_batch(client: AsyncClient, login, owner_sql) -> tuple[W, str, str]:  # type: ignore[no-untyped-def]
    """The three-tier account with web-2 and vol-2 moved to "Batch": the ALB and the database
    are then used by shop-prod and Batch (see the hand-computed test above)."""
    w = await workspace(client, login, owner_sql, "three_tier", bill(three_tier_resources()))
    r = await client.post(
        f"{w.base}/applications",
        headers=w.headers,
        json={
            "connectionId": w.connection,
            "name": "Batch",
            "nodeIds": [P + "i-0a3tweb00000000002", P + "vol-0a3tweb0000000002"],
        },
    )
    assert r.status_code == 201, r.text
    return w, member_group(owner_sql, w, WEB1), r.json()["id"]


async def test_lines_carry_split_users_and_override_version(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    """Stage 3 PR B: the split editor needs every application on a shared resource (with its
    share) and the override version to send back."""
    w, shop, batch = await with_batch(client, login, owner_sql)
    lines = {line["kind"]: line for line in (await app_costs(client, w, batch))["lines"]}
    alb = lines["alb"]
    assert alb["overrideVersion"] == 0
    assert sorted(u["groupId"] for u in alb["users"]) == sorted([shop, batch])
    assert sum(Decimal(u["share"]) for u in alb["users"]) == 1
    # A resource only this application uses has nobody to split with.
    assert lines["ec2_instance"]["users"] == [] and lines["ec2_instance"]["overrideVersion"] == 0
    # ALB node ids hold slashes (the ARN's loadbalancer/app/...); the web sends them encoded.
    path = f"{w.base}/splits/{w.connection}/{quote(alb['nodeId'], safe='')}"
    body = {
        "version": 0,
        "mode": "custom",
        "shares": [{"groupId": shop, "share": "0.25"}, {"groupId": batch, "share": "0.75"}],
    }
    r = await client.put(path, headers=w.headers, json=body)
    assert r.status_code == 200, r.text
    assert r.json()["nodeId"] == alb["nodeId"]
    after = {line["kind"]: line for line in (await app_costs(client, w, batch))["lines"]}["alb"]
    assert (after["overrideVersion"], after["rule"], after["share"]) == (1, "custom", "0.75000")
    assert {u["groupId"]: u["share"] for u in after["users"]} == {shop: "0.25000", batch: "0.75000"}
    assert_reconciles(await listing(client, w))


async def test_override_shares_must_sum_to_one_and_match_groups(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    w = await workspace(client, login, owner_sql, "messy", messy_bill())
    groups = users(owner_sql, w, NAT)
    short = custom(groups)
    short["shares"][0]["share"] = "0.6"
    assert (await put(client, w, NAT, short)).status_code == 422
    six = custom(groups)
    six["shares"][0]["share"] = "0.700001"
    assert (await put(client, w, NAT, six)).status_code == 422
    over = custom(groups)
    over["shares"][0]["share"] = "1.5"
    assert (await put(client, w, NAT, over)).status_code == 422
    other = custom([*groups[:3], str(uuid.uuid4())])
    r = await put(client, w, NAT, other)
    assert r.status_code == 409 and "changed" in r.json()["title"]
    r = await put(client, w, NAT, custom(groups[:3], "0.5"))
    assert r.status_code == 409
    # A resource only one application uses has nothing to split.
    [(solo_node, solo_group)] = owner_sql(
        "SELECT m.node_id, m.group_id FROM map_membership m JOIN map_group g "
        "ON g.id = m.group_id WHERE m.snapshot_id = %s AND m.role = 'member' "
        "AND g.signal <> 'shared' AND NOT EXISTS (SELECT 1 FROM map_membership u "
        "WHERE u.snapshot_id = m.snapshot_id AND u.node_id = m.node_id "
        "AND u.role = 'shared_use') ORDER BY m.node_id LIMIT 1",
        str(w.snapshot),
    )
    body = {"version": 0, "mode": "custom", "shares": [{"groupId": str(solo_group), "share": "1"}]}
    r = await put(client, w, solo_node, body)
    assert r.status_code == 409 and "more than one application" in r.json()["title"]
    assert (
        await put(client, w, P + "i-0nothere", {"version": 0, "mode": "rule"})
    ).status_code == 404
    assert owner_sql(
        "SELECT count(*) FROM map_split_override WHERE connection_id = %s AND node_id = %s",
        w.connection,
        NAT,
    ) == [(0,)]


async def test_override_stale_version_is_409(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    w = await workspace(client, login, owner_sql, "messy", messy_bill())
    groups = users(owner_sql, w, NAT)
    assert (await put(client, w, NAT, custom(groups))).status_code == 200
    r = await put(client, w, NAT, custom(groups, "0.4"))  # still version 0
    assert r.status_code == 409 and r.json()["title"] == CHANGED
    body = {**custom(groups, "0.4"), "version": 1}
    assert (await put(client, w, NAT, body)).json()["version"] == 2


async def test_override_out_of_date_after_merge_falls_back(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    """Review Focus 3: a custom split names the applications at the time; once a merge changes
    them, it is reported out of date and the rule applies again, still summing to 1."""
    w = await workspace(client, login, owner_sql, "messy", messy_bill())
    groups = users(owner_sql, w, NAT)
    assert (await put(client, w, NAT, custom(groups))).status_code == 200
    a, b = groups[0], groups[1]
    [(va,)] = owner_sql("SELECT version FROM map_group WHERE id = %s", a)
    [(vb,)] = owner_sql("SELECT version FROM map_group WHERE id = %s", b)
    r = await client.post(
        f"{w.base}/applications/{a}/merge",
        headers=w.headers,
        json={"version": va, "others": [{"id": b, "version": vb}]},
    )
    assert r.status_code == 200, r.text
    got = await app_costs(client, w, a)
    assert NAT in got["overridesOutOfDate"]
    [line] = [line for line in got["lines"] if line["nodeId"] == NAT]
    assert line["rule"] != "custom"
    shares = owner_sql(
        "SELECT sum(share) FROM map_membership WHERE snapshot_id = %s AND node_id = %s",
        str(w.snapshot),
        NAT,
    )
    assert shares == [(Decimal("1.00000"),)]
    assert_reconciles(await listing(client, w))


async def test_viewer_cannot_override(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    w = await workspace(client, login, owner_sql, "messy", messy_bill())
    groups = users(owner_sql, w, NAT)
    viewer = await as_role(client, login, owner_sql, w.tenant, "viewer")
    assert (await client.get(f"{w.base}/costs", headers=viewer)).status_code == 200
    assert (
        await client.get(f"{w.base}/applications/{groups[0]}/costs", headers=viewer)
    ).status_code == 200
    assert (await put(client, w, NAT, custom(groups), viewer)).status_code == 403
    member = await as_role(client, login, owner_sql, w.tenant, "member")
    assert (await put(client, w, NAT, custom(groups), member)).status_code == 200


async def test_override_audited_without_names(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    w = await workspace(client, login, owner_sql, "messy", messy_bill())
    groups = users(owner_sql, w, NAT)
    assert (await put(client, w, NAT, custom(groups))).status_code == 200
    rows = owner_sql(
        "SELECT action, target_type, target_id, after FROM audit_log WHERE tenant_id = %s "
        "AND action = 'map.split_changed'",
        w.tenant,
    )
    [(_, target_type, target_id, after)] = rows
    assert (target_type, target_id) == ("map_node", NAT)
    assert after["mode"] == "custom" and set(after["shares"]) == set(groups)
    names = [r[0] for r in owner_sql("SELECT name FROM map_group WHERE id = ANY(%s)", groups)]
    text_ = json.dumps(after)
    assert "arn:" not in text_ and not any(n and f'"{n}"' in text_ for n in names)


# --- split data ---------------------------------------------------------------------------------


async def test_split_data_status_and_admin_only_fields(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    w = await workspace(client, login, owner_sql, "three_tier", None)
    r = await client.get(f"{w.base}/split-data", headers=w.headers)
    [admin] = r.json()
    assert admin["connectionId"] == w.connection
    assert (admin["offer"], admin["state"]) == (False, "off")
    assert admin["needsTemplate"] is True and "cloudoptics-access.yaml" in admin["stackUpdateUrl"]
    owner_sql(
        "UPDATE cloud_connection SET stack_name = 'cloudoptics-access', stack_version = '2.2.0' "
        "WHERE id = %s",
        w.connection,
    )
    [admin] = (await client.get(f"{w.base}/split-data", headers=w.headers)).json()
    assert (admin["needsTemplate"], admin["stackVersion"]) == (False, "2.2.0")
    viewer = await as_role(client, login, owner_sql, w.tenant, "viewer")
    [seen] = (await client.get(f"{w.base}/split-data", headers=viewer)).json()
    assert {"stackUpdateUrl", "stackVersion", "needsTemplate"} & set(seen) == set()
    assert seen["state"] == "off"
    # Founder O1: the optional NAT gateway template, served beside the other templates.
    base = get_settings().cfn_template_download_base
    for entry in (admin, seen):
        assert entry["natTemplateUrl"] == f"{base}/nat-cost-allocation.yaml"


async def test_split_check_admin_only_and_rate_limited(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    billing,  # noqa: F811
    monkeypatch,
) -> None:
    w = await workspace(client, login, owner_sql, "three_tier", None)
    owner_sql(
        "UPDATE cloud_connection SET cur_export_arn = %s, role_arn = %s WHERE id = %s",
        EXPORT_ARN,
        "arn:aws:iam::111122223333:role/CloudopticsBillingReader",
        w.connection,
    )
    path = f"{w.base}/split-data/{w.connection}/check"
    assert (await client.post(path, headers=w.headers)).status_code == 404  # offer off
    monkeypatch.setattr(get_settings(), "costmap_split_offer", True)
    member = await as_role(client, login, owner_sql, w.tenant, "member")
    assert (await client.post(path, headers=member)).status_code == 403
    r = await client.post(path, headers=w.headers)
    assert r.status_code == 200, r.text
    assert (r.json()["export"], r.json()["state"], r.json()["offer"]) == ("on", "waiting", True)
    again = await client.post(path, headers=w.headers)
    assert again.status_code == 429 and int(again.headers["Retry-After"]) > 0
    b, _ = billing
    assert len(b.assumed) == 1


# --- access -------------------------------------------------------------------------------------


async def test_cross_tenant_routes_404(client: AsyncClient, login, owner_sql, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    w = await workspace(client, login, owner_sql, "messy", messy_bill())
    groups = users(owner_sql, w, NAT)
    tenant_b, _, headers_b = await connected(client, login, owner_sql)
    monkeypatch.setattr(get_settings(), "costmap_split_offer", True)
    base_b = f"/v1/tenants/{tenant_b}/map"
    assert (
        await client.get(f"{base_b}/applications/{groups[0]}/costs", headers=headers_b)
    ).status_code == 404
    r = await client.put(
        f"{base_b}/splits/{w.connection}/{NAT}", headers=headers_b, json=custom(groups)
    )
    assert r.status_code == 404
    r = await client.post(f"{base_b}/split-data/{w.connection}/check", headers=headers_b)
    assert r.status_code == 404
    assert (await client.get(f"{base_b}/costs", headers=headers_b)).json() == []
    assert (
        await client.get(f"{w.base}/applications/{groups[0]}/costs", headers=headers_b)
    ).status_code == 404
    assert owner_sql(
        "SELECT count(*) FROM map_split_override WHERE connection_id = %s", w.connection
    ) == [(0,)]


async def test_unknown_body_field_is_422(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    w = await workspace(client, login, owner_sql, "messy", messy_bill())
    groups = users(owner_sql, w, NAT)
    assert (
        await put(client, w, NAT, {"version": 0, "mode": "rule", "extra": 1})
    ).status_code == 422
    body = custom(groups)
    body["shares"][0]["note"] = "x"
    assert (await put(client, w, NAT, body)).status_code == 422
    assert (await put(client, w, NAT, {"version": 0, "mode": "even"})).status_code == 422
    dup = custom(groups)
    dup["shares"][1]["groupId"] = groups[0]
    assert (await put(client, w, NAT, dup)).status_code == 422


@pytest.mark.usefixtures("gcp")
async def test_routes_not_reachable_with_invite_session(
    client: AsyncClient, login, owner_sql, request: pytest.FixtureRequest
) -> None:  # type: ignore[no-untyped-def]
    tenant, connection, owner = await connected(client, login, owner_sql)
    box = request.getfixturevalue("outbox")
    to = admin_email()
    assert (await send(client, tenant, owner, to, "gcp")).status_code == 201
    link = link_token(box, to)
    session, _ = await opened(client, box, to)
    raw = session["Authorization"].split(" ", 1)[1]
    attempts = [session, {"Authorization": f"Bearer {raw}"}, {"Authorization": f"Bearer {link}"}]
    base = f"/v1/tenants/{tenant}/map"
    calls = [
        ("GET", f"{base}/costs"),
        ("GET", f"{base}/applications/{uuid.uuid4()}/costs"),
        ("PUT", f"{base}/splits/{connection}/{P}nat-0"),
        ("GET", f"{base}/split-data"),
        ("POST", f"{base}/split-data/{connection}/check"),
    ]
    for method, path in calls:
        for headers in attempts:
            r = await client.request(method, path, headers=headers, json={})
            assert r.status_code in (401, 403), f"{method} {path}: {r.status_code}"


# --- S31: no outside AI, no writes to the customer's billing set-up -----------------------------

LLM_MODULES = (
    "anthropic",
    "openai",
    "google.generativeai",
    "google.genai",
    "mistralai",
    "cohere",
    "ollama",
    "langchain",
    "litellm",
    "typesafe_sdk",
)
WRITE_CALLS = (
    "UpdateExport",
    "CreateExport",
    "PutReportDefinition",
    "update_export",
    "create_export",
    "put_report_definition",
)
# Pure modules: they decide and compute; AWS calls go through permissions/alb_metrics/split_data.
PURE = (
    "allocation.py",
    "costjoin.py",
    "usage_groups.py",
    "costs.py",
    "cost_routes.py",
    "grouping.py",
    "rules.py",
    "graph.py",
    "diagram.py",
    "couldnt_see.py",
    "diagram_routes.py",
)
# S40: whole packages that are pure, matched on the path relative to costmap/ (file names such
# as plan.py repeat across packages). They also import no sqlalchemy (they never touch the
# database) and no anthropic.
PURE_DIRS = ("options/", "moves/", "profile/", "deploy/", "report/")
PURE_DIR_FORBIDDEN = ("boto3", "botocore", "sqlalchemy", "anthropic")
# S40: the one file that may import anthropic (Task 26); it is exempt from the pure rule.
LLM_ALLOWED = ("report/narrative.py",)


def test_no_llm_or_write_calls_in_costmap() -> None:
    files = sorted(COSTMAP.rglob("*.py"))
    assert len(files) > 20
    for path in files:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported += [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.append(node.module)
        rel = path.relative_to(COSTMAP).as_posix()
        allowed_llm = rel in LLM_ALLOWED
        for name in imported:
            if not (allowed_llm and name.startswith("anthropic")):
                assert not name.startswith(LLM_MODULES), (rel, name)
            if path.name in PURE and "/" not in rel:
                assert not name.startswith(("boto3", "botocore")), (rel, name)
            if rel.startswith(PURE_DIRS) and not allowed_llm:
                assert not name.startswith(PURE_DIR_FORBIDDEN), (rel, name)
        strings = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)]
        attrs = [n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)]
        for word in WRITE_CALLS:
            assert word not in attrs, (path.name, word)
            assert not any(isinstance(s, str) and word in s for s in strings), (path.name, word)
        assert "NetworkingFlexCostAllocation" not in source, path.name
        assert "FcaPolicy" not in source.replace("AWS::EC2::FcaPolicy", ""), path.name
        if path.name in PURE:
            assert "boto3.client" not in source and "boto3.Session" not in source, path.name


def test_pure_dirs_cover_the_s5b_packages() -> None:
    """S40: the directory rule reaches every S5b package that exists, and only report/narrative.py
    may import anthropic."""
    assert LLM_ALLOWED == ("report/narrative.py",)
    for package in ("deploy", "profile"):
        files = sorted((COSTMAP / package).glob("*.py"))
        assert files, package
        for path in files:
            assert path.relative_to(COSTMAP).as_posix().startswith(PURE_DIRS), path


# --- captures for the web types -----------------------------------------------------------------


async def test_response_captures_written(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    # With "Batch" the capture holds shared lines (ALB, database) as well as an own line with
    # an EBS child.
    w, shop, _ = await with_batch(client, login, owner_sql)
    entries = (await client.get(f"{w.base}/costs", headers=w.headers)).json()
    for e in entries:  # group ids are uuid7s made in the same instant: order by cost instead
        e["applications"].sort(key=lambda a: (a["costUsd"], a["sharedInUsd"]))
        e["shared"].sort(key=lambda a: a["costUsd"])
    one = await app_costs(client, w, shop)
    split = (await client.get(f"{w.base}/split-data", headers=w.headers)).json()
    ids: dict[str, str] = {}
    WEB_FIXTURES.mkdir(parents=True, exist_ok=True)
    for name, value in (
        ("costmap-costs.json", entries),
        ("costmap-application-costs.json", one),
        ("costmap-split-data.json", split),
    ):
        path = WEB_FIXTURES / name
        path.write_text(
            json.dumps(stable(value, ids), indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        assert json.loads(path.read_text(encoding="utf-8"))
