"""PRD v2 CUR: money is converted and rounded once, on the server (review B1, B2).

The web, the PDF, the CSV and the emails all take their figures from ``fx.shown``: half to even,
to the ISO 4217 minor unit, from the decimal form of each USD amount. ``fx_rate`` is global and
shared by the test session, so each test uses its own dates (2021 here).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from costmap_accounts import ACCOUNT as MAP_ACCOUNT
from costmap_accounts import REGION as MAP_REGION
from httpx import AsyncClient
from test_budgets import workspace
from test_costmap_cost_routes import WEB1, app_costs, listing, member_group
from test_costmap_cost_routes import workspace as map_workspace
from test_cur_api import set_currency
from test_cur_rates import add_rates
from test_exports import as_dicts, download, export

from cloudoptics.costmap import costs
from cloudoptics.exports import service as exports
from cloudoptics.fx import book, shown
from cloudoptics.fx import view as fx_view

D = Decimal

#: The cases every surface is checked against, shared with the web's money.test.ts (review B1).
CASES: list[dict[str, Any]] = json.loads(
    (Path(__file__).resolve().parents[3] / "apps/web/src/lib/money-cases.json").read_text("utf-8")
)["cases"]


def rates(
    currency: str, by_day: dict[date, str | None], *, estimated: bool = False
) -> book.RateBook:
    days = {
        d: None if r is None else book.ViewQuote(currency, D(r), d, "official", "manual", estimated)
        for d, r in by_day.items()
    }
    first, last = min(days), max(days)
    return book.RateBook(currency, "official", first, last, days, last)


DAY = date(2021, 7, 5)


@pytest.mark.parametrize(
    ("usd", "rate", "amount", "words"),
    [
        # The reviewer's cases: half a kobo rounds to even, as in the email.
        ("10.25", "1500.5", "15380.12", "NGN 15,380.12"),
        ("10.01", "1530.5", "15320.30", "NGN 15,320.30"),
        # A credit is negative and rounds the same way.
        ("-10.25", "1500.5", "-15380.12", "NGN -15,380.12"),
    ],
)
def test_cur_ac7_converted_once_half_even(usd: str, rate: str, amount: str, words: str) -> None:
    shower = shown.Shower("NGN", rates("NGN", {DAY: rate}))
    got = shower.on(usd, DAY)
    assert (got.amount_text, got.words(), got.rate_text) == (amount, words, f"{D(rate):.6f}")
    # A float reads through its shortest decimal form, never its binary value.
    assert shower.on(float(usd), DAY).amount_text == amount


@pytest.mark.parametrize(
    ("usd", "amount"),
    [("2.675", "2.68"), ("0.125", "0.12"), ("-0.125", "-0.12"), ("-0.001", "0.00")],
)
def test_cur_ac7_usd_rounds_half_even_from_the_decimal(usd: str, amount: str) -> None:
    # 2.675 as a binary float is 2.67499999...: rounding the float would give 2.67.
    assert shown.usd(float(usd)).amount_text == amount
    assert shown.USD_SHOWER.latest(float(usd)).amount_text == amount


def test_cur_ac7_minor_units_follow_iso_4217() -> None:
    assert shown.round_money(D("1234.5"), "RWF") == D("1234")  # half to even, no minor unit
    assert shown.round_money(D("1.2345"), "KWD") == D("1.234")
    assert shown.round_money(D("1.235"), "GBP") == D("1.24")


def test_cur_ac7_estimated_rates_say_so() -> None:
    shower = shown.Shower("NGN", rates("NGN", {DAY: "1500"}, estimated=True))
    assert shower.on(2, DAY).words() == "≈NGN 3,000.00"
    assert shower.latest(2).estimated is True


def test_cur_ac7_no_rate_stays_in_usd_and_says_so() -> None:
    shower = shown.Shower("NGN", rates("NGN", {DAY: None}))
    got = shower.on("2.675", DAY)
    assert (got.currency, got.amount_text, got.no_rate) == ("USD", "2.68", True)
    assert got.words() == "USD 2.68 (no NGN rate)"


def test_cur_ac7_a_sum_converts_each_day_then_rounds_once() -> None:
    """Review B2's case: 1500 on day 1, 1600 on day 2; EC2 $100 on day 1, S3 $100 with a $50
    credit on day 2."""
    d1, d2 = DAY, DAY + timedelta(days=1)
    shower = shown.Shower("NGN", rates("NGN", {d1: "1500", d2: "1600"}))
    ec2 = shower.days({d1: D(100)})
    s3 = shower.days({d2: D(100) + D(-50)})
    assert (ec2.amount_text, s3.amount_text) == ("150000.00", "80000.00")
    both = shower.days({d1: D(100), d2: D(50)})
    assert both.amount_text == "230000.00"
    assert (both.rate, both.rate_date) == (None, d2)  # several rates: the tooltip says so
    assert ec2.rate == D(1500)
    # Many days at half a kobo each: rounded once at the end, not day by day.
    halves = shower.days({d1: D("0.00001"), d2: D("0.00001")})
    assert halves.amount_text == "0.03"  # 0.015 + 0.016, not 0.02 + 0.02
    # A day with spend and no rate leaves the sum in USD.
    gap = shown.Shower("NGN", rates("NGN", {d1: "1500", d2: None})).days({d1: 1, d2: 1})
    assert (gap.no_rate, gap.currency, gap.amount_text) == (True, "USD", "2.00")
    # A day with nothing spent needs no rate.
    quiet = shown.Shower("NGN", rates("NGN", {d1: "1500", d2: None})).days({d1: 1, d2: 0})
    assert (quiet.no_rate, quiet.amount_text) == (False, "1500.00")


async def test_cur_ac7_show_endpoint(client: AsyncClient, login, owner_sql) -> None:
    tenant, headers, _ = await workspace(client, login, owner_sql)
    url = f"/v1/tenants/{tenant['id']}/fx/show"
    d = date(2021, 7, 12)
    add_rates(
        owner_sql,
        [
            ("NGN", d, "official", "1500.5", "manual"),
            ("NGN", d + timedelta(days=1), "official", "1530.5", "manual"),
        ],
    )
    body = {
        "today": str(d + timedelta(days=1)),
        "amounts": [
            {"usd": "10.25", "day": str(d)},
            {"usd": "10.01"},
            {"usd": "2.675", "usdOnly": True},
            {"days": [[str(d), "100"], [str(d + timedelta(days=1)), "-50.5"]]},
        ],
    }
    usd = (await client.post(url, json=body, headers=headers)).json()
    assert usd["currency"] == "USD"
    assert [a["amount"] for a in usd["amounts"]] == ["10.25", "10.01", "2.68", "49.50"]
    await set_currency(client, headers, "NGN")
    r = await client.post(url, json=body, headers=headers)
    assert r.status_code == 200, r.text
    got = r.json()["amounts"]
    assert [a["amount"] for a in got] == ["15380.12", "15320.30", "2.68", "72759.75"]
    assert got[0] == {
        "amount": "15380.12",
        "currency": "NGN",
        "kind": "day",
        "estimated": False,
        "rate": "1500.500000",
        "rateDate": str(d),
        "basis": "official",
        "noRate": False,
    }
    assert got[2]["currency"] == "USD" and got[2]["kind"] == "usd"
    # Bad input is refused, not guessed at.
    for bad in (
        {"amounts": [{}]},
        {"amounts": [{"usd": "1", "days": []}]},
        {"amounts": [{"usd": "NaN"}]},
        {"amounts": [{"usd": "1e16"}]},
        {"amounts": [{"usd": "1", "day": "2001-01-01"}, {"usd": "1", "day": "2021-01-01"}]},
    ):
        assert (await client.post(url, json=bad, headers=headers)).status_code == 422, bad


async def test_cur_ac7_r2_show_caps_the_days_in_one_call(
    client: AsyncClient, login, owner_sql
) -> None:
    """Review round 2, item 8: 2,000 amounts of 400 days each was 800,000 conversions in one
    call from any viewer. A call now converts at most 20,000 days of amounts (an amount on
    its own counts one), else 413 with what to do."""
    tenant, headers, _ = await workspace(client, login, owner_sql)
    await set_currency(client, headers, "NGN")
    url = f"/v1/tenants/{tenant['id']}/fx/show"
    d = date(2021, 7, 12)
    add_rates(
        owner_sql,
        [("NGN", d + timedelta(days=i), "official", "1500", "manual") for i in range(400)],
    )
    days = [[str(d + timedelta(days=i)), "1"] for i in range(400)]
    full = {"today": str(d), "amounts": [{"days": days}] * 50}  # 20,000 days: allowed
    r = await client.post(url, json=full, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["amounts"][0]["amount"] == "600000.00"
    for over in (
        {"today": str(d), "amounts": [{"days": days}] * 50 + [{"usd": "1"}]},
        {"today": str(d), "amounts": [{"days": days[:11]}] * 2000},  # 22,000
    ):
        r = await client.post(url, json=over, headers=headers)
        assert r.status_code == 413, len(over["amounts"])
        assert r.json()["title"] == "Ask for at most 20,000 days of amounts in one call."


async def test_cur_ac7_r2_show_names_the_rates_version(
    client: AsyncClient, login, owner_sql
) -> None:
    """Review round 2, item 10: the page kept converted amounts for 10 minutes whatever
    happened to the rates. Each answer now names the rates' and the workspace's data version,
    and a new rate gives a new version, so the page drops what it kept."""
    tenant, headers, _ = await workspace(client, login, owner_sql)
    await set_currency(client, headers, "NGN")
    url = f"/v1/tenants/{tenant['id']}/fx/show"
    d = date(2021, 7, 12)
    add_rates(owner_sql, [("NGN", d, "official", "1500", "manual")])
    body = {"today": str(d), "amounts": [{"usd": "1"}]}
    first = (await client.post(url, json=body, headers=headers)).json()
    again = (await client.post(url, json=body, headers=headers)).json()
    assert first["version"] == again["version"] and first["amounts"][0]["amount"] == "1500.00"
    add_rates(owner_sql, [("NGN", d, "official", "1600", "manual")])
    after = (await client.post(url, json=body, headers=headers)).json()
    assert after["version"] != first["version"]
    assert after["amounts"][0]["amount"] == "1600.00"


async def test_cur_ac8_r2_budget_csv_amount_in_the_readers_currency(
    client: AsyncClient, login, owner_sql
) -> None:
    """Review round 2, item 3: a budget's amount in the reader's currency is worked out from
    the amount as set, never through its USD rounded to cents. NGN 1,000,000 read in NGN is
    NGN 1,000,000.00 (it printed 999,993.22); GBP 500 read in NGN is 500 / 0.79 x 1600.37,
    rounded once."""
    tenant, admin, _ = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    # The export reads the rate of the UTC day (a local date runs ahead after midnight in Lagos).
    today = datetime.now(UTC).date()
    add_rates(
        owner_sql,
        [
            ("NGN", today, "official", "1600.37", "manual"),
            ("GBP", today, "official", "0.79", "manual"),
        ],
    )
    for name, amount, currency in (("Lagos", 1000000, "NGN"), ("London", 500, "GBP")):
        r = await client.post(
            f"/v1/tenants/{tid}/budgets",
            json={"name": name, "amount": amount, "currency": currency},
            headers=admin,
        )
        assert r.status_code == 201, r.text
    await set_currency(client, admin, "NGN")
    done = await export(client, tid, admin, kind="budgets")
    rows = {r["name"]: r for r in as_dicts(await download(client, done["downloadUrl"], admin))}
    assert rows["Lagos"]["amount_in_ngn"] == "1000000.00"
    assert rows["London"]["amount_in_ngn"] == "1012892.41"  # 632.911392... x 1600.37
    await set_currency(client, admin, "GBP")
    done = await export(client, tid, admin, kind="budgets")
    rows = {r["name"]: r for r in as_dicts(await download(client, done["downloadUrl"], admin))}
    assert rows["London"]["amount_in_gbp"] == "500.00"
    assert rows["Lagos"]["amount_in_gbp"] == "493.64"  # 1,000,000 / 1600.37 x 0.79


async def test_cur_ac8_r2_budget_csv_own_currency_needs_no_rate(
    client: AsyncClient, login, owner_sql
) -> None:
    """A budget read in its own currency is the amount as set, rate or no rate: GBP 500 is
    GBP 500.00 for a GBP reader before any GBP rate exists (converted through a rate it would
    be empty)."""
    tenant, admin, _ = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    r = await client.post(
        f"/v1/tenants/{tid}/budgets",
        json={"name": "Kent", "amount": 500, "currency": "GBP"},
        headers=admin,
    )
    assert r.status_code == 201, r.text
    await set_currency(client, admin, "GBP")
    done = await export(client, tid, admin, kind="budgets")
    rows = {r["name"]: r for r in as_dicts(await download(client, done["downloadUrl"], admin))}
    assert rows["Kent"]["amount_in_gbp"] == "500.00"


def bill(
    owner_sql, tenant, connection, day: date, service: str, usd: str, category: str = "Usage"
) -> None:  # type: ignore[no-untyped-def]
    owner_sql(
        "INSERT INTO cost_daily (tenant_id, connection_id, usage_date, billing_period, "
        "provider_account_id, service_code, service_name, service_category, charge_category, "
        "billed_cost_usd, effective_cost_usd, net_cost_usd, data_version) VALUES (%s, %s, %s, "
        "%s, '111122223333', %s, %s, 'Compute', %s, %s, %s, %s, 'v1')",
        tenant["id"], connection, day, day.replace(day=1), service, service, category,
        D(usd), D(usd), D(usd),
    )  # fmt: skip


#: Review B2: 1500 on day 1, 1600 on day 2; EC2 $100 on day 1; S3 $100 and a $50 credit on day 2.
B2_DAY = date(2021, 9, 1)


async def b2_workspace(client: AsyncClient, login, owner_sql):  # type: ignore[no-untyped-def]
    tenant, headers, connection = await workspace(client, login, owner_sql)
    d1, d2 = B2_DAY, B2_DAY + timedelta(days=1)
    add_rates(
        owner_sql,
        [("NGN", d1, "official", "1500", "manual"), ("NGN", d2, "official", "1600", "manual")],
    )
    bill(owner_sql, tenant, connection, d1, "AmazonEC2", "100")
    bill(owner_sql, tenant, connection, d2, "AmazonS3", "100")
    bill(owner_sql, tenant, connection, d2, "AmazonS3", "-50", "Credit")
    await set_currency(client, headers, "NGN")
    return tenant, headers, connection


async def test_cur_ac7_b2_overview_breakdown_converts_each_item_day_by_day(
    client: AsyncClient, login, owner_sql
) -> None:
    tenant, headers, _ = await b2_workspace(client, login, owner_sql)
    params = {"month": "2021-09", "today": "2021-10-15"}
    r = await client.get(
        f"/v1/tenants/{tenant['id']}/costs/breakdown", params=params, headers=headers
    )
    assert r.status_code == 200, r.text
    items = {i["key"]: i for i in r.json()["items"]}
    # A month rate weighted by spend would give 155,000.00 (before credits) or 153,333.33
    # (after): each item takes its own days' rates.
    assert items["AmazonEC2"]["shown"]["amount"] == "150000.00"
    assert items["AmazonS3"]["shown"]["amount"] == "80000.00"
    assert r.json()["totalShown"]["amount"] == "230000.00"
    assert items["AmazonEC2"]["amount"] == 100.0  # USD as before
    summary = (
        await client.get(
            f"/v1/tenants/{tenant['id']}/costs/summary", params=params, headers=headers
        )
    ).json()
    assert summary["monthToDate"]["effectiveShown"]["amount"] == "230000.00"


@pytest.mark.parametrize("case", CASES, ids=[c["usd"] for c in CASES])
async def test_cur_ac4_b1_one_figure_on_every_surface(
    client: AsyncClient, login, owner_sql, case: dict[str, Any]
) -> None:
    """Review B1: the API, the CSV and the email give the same figure (the web half of this
    check, in money.test.ts, lays out the API's string and gets the same digits)."""
    d = date(2021, 8, 2) + timedelta(days=CASES.index(case))
    tenant, headers, _ = await workspace(client, login, owner_sql)
    if case["currency"] != "USD":
        add_rates(owner_sql, [(case["currency"], d, "official", case["rate"], "manual")])
        await set_currency(client, headers, case["currency"])
    # The API (POST /fx/show), as the web and its PDF get it.
    r = await client.post(
        f"/v1/tenants/{tenant['id']}/fx/show",
        json={"amounts": [{"usd": case["usd"], "day": str(d)}], "today": str(d)},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    (api,) = r.json()["amounts"]
    assert (api["amount"], api["currency"]) == (case["amount"], case["currency"])
    # The CSV: the exports' converted cell for the same amount at the same quote.
    quote = book.ViewQuote(case["currency"], D(case["rate"]), d, "official", "manual", False)
    assert exports.cell(exports._at(D(case["usd"]), quote)) == case["amount"]
    # A float USD amount from the database reads the same (2.675 is not 2.67499...).
    assert exports.cell(exports._at(float(case["usd"]), quote)) == case["amount"]
    # The email: the wording every email uses.
    rates = book.RateBook(case["currency"], "official", d, d, {d: quote}, d)
    words = fx_view.Wording(case["currency"], rates)
    assert words.on(D(case["usd"]), d) == case["words"]
    # The words and the web's text carry the same digits and sign.
    figure = case["words"].split(" ")[-1]
    assert figure.lstrip("-") in case["web"]
    assert figure.startswith("-") == case["web"].startswith("-")


async def test_cur_ac7_b2_report_drivers_convert_each_day(
    client: AsyncClient, login, owner_sql
) -> None:
    """Review B2: the monthly report's drivers, each day at its own rate."""
    tenant, headers, _ = await b2_workspace(client, login, owner_sql)
    r = await client.get(f"/v1/tenants/{tenant['id']}/reports/2021-09", headers=headers)
    assert r.status_code == 200, r.text
    report = r.json()["report"]
    ngn = report["views"]["NGN"]
    drivers = {d["serviceCode"]: v for d, v in zip(report["drivers"], ngn["drivers"], strict=True)}
    assert drivers["AmazonEC2"]["usd"]["amount"] == "150000.00"
    assert drivers["AmazonS3"]["usd"]["amount"] == "80000.00"
    assert ngn["total"]["amount"] == "230000.00"


async def test_cur_ac7_b2_csv_converts_each_day(client: AsyncClient, login, owner_sql) -> None:
    """Review B2: the CSV, each day at its own rate (with the rate's basis and date, B3)."""
    tenant, headers, _ = await b2_workspace(client, login, owner_sql)
    done = await export(
        client,
        tenant["id"],
        headers,
        kind="costs",
        start="2021-09-01",
        end="2021-09-30",
        groupBy=["service"],
    )
    rows = {
        r["service_code"]: r for r in as_dicts(await download(client, done["downloadUrl"], headers))
    }
    assert rows["AmazonEC2"]["amortised_cost_in_ngn"] == "150000.00"
    assert rows["AmazonEC2"]["rate_ngn_per_usd"] == "1500.000000"
    assert rows["AmazonS3"]["amortised_cost_in_ngn"] == "80000.00"
    assert (rows["AmazonS3"]["rate_basis"], rows["AmazonS3"]["rate_date"]) == (
        "official", "2021-09-02"
    )  # fmt: skip
    # One row over both days: 100 x 1,500 + 50 x 1,600 = 230,000, not 150 x one rate.
    done = await export(
        client,
        tenant["id"],
        headers,
        kind="costs",
        start="2021-09-01",
        end="2021-09-30",
        groupBy=["account"],
    )
    [account] = as_dicts(await download(client, done["downloadUrl"], headers))
    assert account["amortised_cost_usd"] == "150.00"
    assert account["amortised_cost_in_ngn"] == "230000.00"
    assert (account["rate_basis"], account["rate_date"]) == ("official", "2021-09-02")


def map_bill(
    owner_sql,
    w,
    day: date,
    service: str,
    usage_type: str | None,
    resource: str | None,
    usd: str,
    category: str = "Usage",
) -> None:  # type: ignore[no-untyped-def]
    """One day's bill for a cost map fixture account: its daily total and, with a resource,
    the resource's line (as ingestion stores both)."""
    owner_sql(
        "INSERT INTO cost_daily (tenant_id, connection_id, usage_date, billing_period, "
        "provider_account_id, service_code, service_name, service_category, region_id, usage_type, "
        "charge_category, billed_cost_usd, effective_cost_usd, net_cost_usd, data_version) VALUES "
        "(%s, %s, %s, %s, %s, %s, %s, 'Compute', %s, %s, %s, %s, %s, %s, 'v1')",
        w.tenant, w.connection, day, day.replace(day=1), MAP_ACCOUNT, service, service, MAP_REGION,
        usage_type, category, D(usd), D(usd), D(usd),
    )  # fmt: skip
    if resource:
        owner_sql(
            "INSERT INTO cost_resource_daily (tenant_id, connection_id, provider, usage_date, "
            "billing_period, provider_account_id, service_code, region_id, usage_type, "
            "resource_id, effective_cost_usd, usage_quantity) VALUES (%s, %s, 'aws', %s, %s, %s, "
            "%s, %s, %s, %s, %s, 1)",
            w.tenant, w.connection, day, day.replace(day=1), MAP_ACCOUNT, service, MAP_REGION,
            usage_type, resource, D(usd),
        )  # fmt: skip


async def test_cur_ac7_b2_cost_map_converts_each_resource_day_by_day(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    """Review B2 on the cost map: web-1 (EC2) billed $100 on day 1 only, the S3 bucket $100 and
    a $50 credit on day 2 only. A blended period rate (1,533.33) would show web-1 as
    ₦153,333.33; each resource takes its own days' rates."""
    w = await map_workspace(client, login, owner_sql, "three_tier", None)
    d1, d2 = B2_DAY, B2_DAY + timedelta(days=1)
    add_rates(
        owner_sql,
        [("NGN", d1, "official", "1500", "manual"), ("NGN", d2, "official", "1600", "manual")],
    )
    map_bill(owner_sql, w, d1, "AmazonEC2", "USE1-BoxUsage:t3.medium", WEB1.split(":")[-1], "100")
    map_bill(owner_sql, w, d2, "AmazonS3", "USE1-TimedStorage-ByteHrs", "shop-prod-flowlogs", "100")
    map_bill(owner_sql, w, d2, "AmazonS3", None, None, "-50", "Credit")
    # A later day still filling, so day 2 is the period's last complete day.
    map_bill(
        owner_sql, w, d2 + timedelta(days=1), "AmazonS3", "USE1-TimedStorage-ByteHrs", None, "0"
    )
    assert await costs.compute_costs(uuid.UUID(w.tenant), uuid.UUID(w.connection)) == "costed"
    await set_currency(client, w.headers, "NGN")

    entry = await listing(client, w)
    assert entry["period"] == {"start": "2021-09-01", "through": "2021-09-02", "days": 2}
    assert entry["fxMissing"] is False
    # The rate note (review round 2, items 2 and 4): the ledger's own day rates weighted by each
    # day's spend before credits, 100 at 1500 and 100 at 1600; never 1,533.33 (after credits).
    assert entry["fx"] == {
        "currency": "NGN", "rate": "1550.000000", "estimated": False, "basis": "official",
        "standIn": False,
    }  # fmt: skip
    assert entry["totalShown"]["amount"] == "230000.00"
    assert [n["costShown"]["amount"] for n in entry["notTied"]] == ["-80000.00"]
    summary = {p["key"]: p["shown"]["amount"] for p in entry["summary"]}
    assert summary["not-tied-Credit"] == "-80000.00"
    assert sum(D(v) for v in summary.values()) == D("230000.00")
    group = member_group(owner_sql, w, WEB1)
    lines = {line["nodeId"]: line for line in (await app_costs(client, w, group))["lines"]}
    assert lines[WEB1]["allocatedShown"]["amount"] == "150000.00"
    assert lines[WEB1]["nodeCostShown"]["amount"] == "150000.00"
    r = await client.get(f"{w.base}/applications/{group}/diagram", headers=w.headers)
    assert r.status_code == 200, r.text
    nodes = {n["nodeId"]: n for n in r.json()["nodes"]}
    assert nodes[WEB1]["allocatedShown"]["amount"] == "150000.00"


async def test_cur_ac6_r2_cost_map_rate_note_never_turns_negative(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    """The reviewer's probe (round 2, item 2): +$100 on a day at 1500 and a -$95 credit on a day
    at 1600 averaged after credits to -400 a dollar (Tune moves then showed a $50 saving as
    -NGN 20,000.00). Weighted by spend before credits, the note says 1,500."""
    w = await map_workspace(client, login, owner_sql, "three_tier", None)
    d1 = date(2021, 10, 1)
    d2 = d1 + timedelta(days=1)
    add_rates(
        owner_sql,
        [("NGN", d1, "official", "1500", "manual"), ("NGN", d2, "official", "1600", "manual")],
    )
    map_bill(owner_sql, w, d1, "AmazonEC2", "USE1-BoxUsage:t3.medium", WEB1.split(":")[-1], "100")
    map_bill(owner_sql, w, d2, "AmazonS3", None, None, "-95", "Credit")
    map_bill(
        owner_sql, w, d2 + timedelta(days=1), "AmazonS3", "USE1-TimedStorage-ByteHrs", None, "0"
    )
    assert await costs.compute_costs(uuid.UUID(w.tenant), uuid.UUID(w.connection)) == "costed"
    await set_currency(client, w.headers, "NGN")
    entry = await listing(client, w)
    assert entry["fx"]["rate"] == "1500.000000"
    assert entry["totalShown"]["amount"] == "-2000.00"  # 150,000 - 152,000, each day its own


async def test_cur_ac6_r2_rate_note_weights_a_mixed_day_by_spend_before_credits(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    """Round 2, item 2: a day with usage and a credit weighs what was spent before the credit.
    $100 at 1500, then $100 and a -$95 credit at 1700: (100 x 1500 + 100 x 1700) / 200 = 1600.
    Weighted after credits it would read 1,509.52, the credit pulling the note towards one day."""
    w = await map_workspace(client, login, owner_sql, "three_tier", None)
    d1 = date(2021, 11, 1)
    d2 = d1 + timedelta(days=1)
    add_rates(
        owner_sql,
        [("NGN", d1, "official", "1500", "manual"), ("NGN", d2, "official", "1700", "manual")],
    )
    map_bill(owner_sql, w, d1, "AmazonEC2", "USE1-BoxUsage:t3.medium", WEB1.split(":")[-1], "100")
    map_bill(owner_sql, w, d2, "AmazonEC2", "USE1-BoxUsage:t3.medium", WEB1.split(":")[-1], "100")
    map_bill(owner_sql, w, d2, "AmazonS3", None, None, "-95", "Credit")
    map_bill(
        owner_sql, w, d2 + timedelta(days=1), "AmazonS3", "USE1-TimedStorage-ByteHrs", None, "0"
    )
    assert await costs.compute_costs(uuid.UUID(w.tenant), uuid.UUID(w.connection)) == "costed"
    await set_currency(client, w.headers, "NGN")
    entry = await listing(client, w)
    assert entry["fx"] == {
        "currency": "NGN",
        "rate": "1600.000000",
        "estimated": False,
        "basis": "official",
        "standIn": False,
    }
    assert entry["totalShown"]["amount"] == "158500.00"  # 150,000 + 170,000 - 161,500


async def test_cur_ac7_cost_map_without_a_days_rate_stays_in_usd(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    """Fail closed: a day with spend and no rate keeps the whole cost map in USD, saying so,
    rather than leaving that day out or giving it another day's rate."""
    w = await map_workspace(client, login, owner_sql, "three_tier", None)
    d1 = date(2016, 5, 1)
    d2 = d1 + timedelta(days=1)
    add_rates(owner_sql, [("GBP", d2, "official", "0.75", "manual")])
    map_bill(owner_sql, w, d1, "AmazonEC2", "USE1-BoxUsage:t3.medium", WEB1.split(":")[-1], "100")
    map_bill(owner_sql, w, d2, "AmazonS3", "USE1-TimedStorage-ByteHrs", "shop-prod-flowlogs", "100")
    map_bill(
        owner_sql, w, d2 + timedelta(days=1), "AmazonS3", "USE1-TimedStorage-ByteHrs", None, "0"
    )
    assert await costs.compute_costs(uuid.UUID(w.tenant), uuid.UUID(w.connection)) == "costed"
    await set_currency(client, w.headers, "GBP")

    entry = await listing(client, w)
    assert entry["fxMissing"] is True
    assert entry["totalShown"] == {**entry["totalShown"], "amount": "200.00", "currency": "USD"}
    assert entry["totalShown"]["noRate"] is True
    group = member_group(owner_sql, w, WEB1)
    lines = {line["nodeId"]: line for line in (await app_costs(client, w, group))["lines"]}
    assert lines[WEB1]["allocatedShown"]["currency"] == "USD"
    assert lines[WEB1]["allocatedShown"]["amount"] == "100.00"
