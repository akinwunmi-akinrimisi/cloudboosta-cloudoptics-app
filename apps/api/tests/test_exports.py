"""CSV exports and their async operation (PRD US-7.2, docs/09 §3.2, WBS API-7)."""

from __future__ import annotations

import csv
import io
import json
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from test_anomalies import cost
from test_budgets import OTHER, workspace
from test_digest import gbp_rates, member, recommendation
from test_ingestion import connected
from test_ingestion_split import _store, aggregate

from cloudoptics.exports import jobs, service
from cloudoptics.exports import routes as export_routes
from cloudoptics.fx import book
from cloudoptics.ingestion.pipeline import LoadedExport
from cloudoptics.ingestion.source import Manifest
from cloudoptics.platform.settings import get_settings
from cur_fixture import BillingPeriod, generate

SEP = date(2026, 9, 1)
ACCOUNT = "111122223333"


def rows_of(body: str) -> list[list[str]]:
    assert body.startswith("\ufeff")  # spreadsheets read UTF-8 accents with the mark
    return list(csv.reader(io.StringIO(body[1:])))


def as_dicts(body: str) -> list[dict[str, str]]:
    header, *rows = rows_of(body)
    return [dict(zip(header, r, strict=True)) for r in rows]


async def export(
    client: AsyncClient, tid: str, headers: dict[str, str], **body: Any
) -> dict[str, Any]:
    r = await client.post(f"/v1/tenants/{tid}/exports", json=body, headers=headers)
    assert r.status_code in (201, 202), r.text
    return dict(r.json())


async def download(client: AsyncClient, url: str, headers: dict[str, str]) -> str:
    r = await client.get(url, headers=headers)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "text/csv; charset=utf-8"
    assert r.headers["cache-control"] == "no-store"
    return r.content.decode("utf-8")


def tagged_cost(owner_sql, tenant, connection, day: date, usd: float, tags: dict[str, str]):  # type: ignore[no-untyped-def]
    digest = uuid.uuid5(uuid.NAMESPACE_OID, json.dumps(tags, sort_keys=True)).bytes
    owner_sql(
        "INSERT INTO tag_set (tenant_id, hash, tags) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
        tenant["id"],
        digest,
        json.dumps(tags),
    )
    owner_sql(
        "INSERT INTO cost_daily (tenant_id, connection_id, usage_date, billing_period, "
        "provider_account_id, service_code, service_name, service_category, region_id, usage_type, "
        "charge_category, tag_set_hash, billed_cost_usd, effective_cost_usd, net_cost_usd, "
        "data_version) VALUES (%s, %s, %s, %s, %s, 'AmazonS3', 'Amazon S3', 'Storage', "
        "'eu-west-2', 'TimedStorage', 'Usage', %s, %s, %s, %s, 'v1')",
        tenant["id"],
        connection,
        day,
        day.replace(day=1),
        OTHER,
        digest,
        usd,
        usd,
        usd,
    )


def test_cells_that_look_like_formulas_are_neutralised() -> None:
    for risky in ("=1+1", "+1", "-2", "@SUM(A1)", "\tx", "\rx", "\nx", "  =HYPERLINK(1)"):
        assert service.cell(risky) == "'" + risky
    assert service.cell("Amazon S3") == "Amazon S3"
    assert service.cell("") == ""
    # Numbers stay numbers: a credit is negative, and is not text.
    assert service.cell(-20.0) == "-20.00"
    assert service.cell(1.23456, 4) == "1.2346"
    assert service.cell(3) == "3"
    assert service.cell(None) == "" and service.cell(True) == "true"
    assert service.cell(datetime(2026, 9, 1, 10, tzinfo=UTC)) == "2026-09-01T10:00:00Z"
    assert service.evidence_summary(
        [{"kind": "state", "value": "available", "sinceDays": 12.5}, {"kind": "x", "value": None}]
    ) == ("state: available (sinceDays=12.5); x:")
    assert service.content_disposition('a"b.csv') == 'attachment; filename="cloudoptics-export.csv"'


async def test_cur_ac4_costs_export_by_service_account_and_tag_in_the_readers_currency(
    client: AsyncClient, login, owner_sql
) -> None:
    tenant, admin, connection = await workspace(client, login, owner_sql, country="ZA")
    tid = tenant["id"]
    # The admin reads GBP (CUR AC3): the export follows (AC4), whatever the workspace pays in.
    me = (await client.patch("/v1/me", json={"currency": "GBP"}, headers=admin)).json()
    gbp = gbp_rates(
        owner_sql, me["id"], {SEP + timedelta(days=i): 0.7 + 0.05 * i for i in range(3)}
    )
    # A hostile account name and tag value: both come from the customer's AWS.
    owner_sql(
        "UPDATE cloud_account SET name = %s WHERE tenant_id = %s AND provider_account_id = %s",
        '=HYPERLINK("http://evil")',
        tid,
        OTHER,
    )
    for i in range(3):
        day = SEP + timedelta(days=i)
        cost(owner_sql, tenant, connection, day, 10)
        tagged_cost(owner_sql, tenant, connection, day, 2, {"team": "@payments", "env": "prod"})
    cost(owner_sql, tenant, connection, SEP + timedelta(days=1), -5, category="Credit")
    cost(owner_sql, tenant, connection, SEP + timedelta(days=2), 30, category="Tax")
    # October has spend but no rate: no local amount rather than a wrong one.
    cost(owner_sql, tenant, connection, date(2026, 10, 1), 7)

    done = await export(
        client,
        tid,
        admin,
        kind="costs",
        start="2026-09-01",
        end="2026-10-15",
        groupBy=["service", "account", "tag"],
        tagKey="team",
    )
    assert done["status"] == "succeeded" and done["progress"] == 100
    assert done["rowCount"] == 3 and done["fileName"] == "cloudoptics-costs-20260901-20261015.csv"
    assert done["params"]["groupBy"] == ["service", "account", "tag"]
    assert done["params"]["view"]["currency"] == "GBP"
    assert done["downloadUrl"] == f"/v1/tenants/{tid}/exports/{done['id']}/download"
    body = await download(client, done["downloadUrl"], admin)
    header, *rows = rows_of(body)
    assert header == [
        "period_start", "period_end", "service_code", "service_name", "account_id",
        "account_name", "tag:team", "amortised_cost_usd", "billed_cost_usd",
        "amortised_cost_in_gbp", "rate_gbp_per_usd", "rate_basis", "rate_date",
        "rate_estimated", "provider",
    ]  # fmt: skip
    assert rows == [
        # EC2: 30 - 5 credit (tax left out), each day at its rate: 7 + 3.75 + 8 (AC7).
        ["2026-09-01", "2026-09-30", "AmazonEC2", "Amazon EC2", ACCOUNT, ACCOUNT, "",
         "25.00", "25.00", "18.75", "0.750000", "official", "2026-09-03", "false", "aws"],
        ["2026-09-01", "2026-09-30", "AmazonS3", "Amazon S3", OTHER,
         "'=HYPERLINK(\"http://evil\")", "'@payments", "6.00", "6.00", "4.50", "0.750000",
         "official", "2026-09-03", "false", "aws"],
        # No GBP rate: empty, never 0 and never the USD figure (fail closed).
        ["2026-10-01", "2026-10-15", "AmazonEC2", "Amazon EC2", ACCOUNT, ACCOUNT, "",
         "7.00", "7.00", "", "", "", "", "", "aws"],
    ]  # fmt: skip

    # By day, one account, with tax; no dimension.
    daily = await export(
        client,
        tid,
        admin,
        kind="costs",
        start="2026-09-01",
        end="2026-09-30",
        granularity="day",
        groupBy=[],
        accountId=ACCOUNT,
        includeTax=True,
    )
    lines = as_dicts(await download(client, daily["downloadUrl"], admin))
    assert [(r["period_start"], r["amortised_cost_usd"]) for r in lines] == [
        ("2026-09-01", "10.00"),
        ("2026-09-02", "5.00"),
        ("2026-09-03", "40.00"),
    ]

    # Without gzip the stored file is inflated on the way out.
    r = await client.get(daily["downloadUrl"], headers={**admin, "Accept-Encoding": "identity"})
    assert "content-encoding" not in r.headers
    assert r.content.decode("utf-8").count("\r\n") == 4
    assert r.headers["content-disposition"] == (
        'attachment; filename="cloudoptics-costs-20260901-20260930.csv"'
    )

    base = f"/v1/tenants/{tid}/exports"
    for bad in (
        {"kind": "costs", "start": "2026-09-02", "end": "2026-09-01"},
        {"kind": "costs", "start": "2025-01-01", "end": "2026-09-01"},
        {"kind": "costs", "start": "2026-09-01", "end": "2026-09-02", "groupBy": ["tag"]},
        {"kind": "costs", "start": "2026-09-01", "end": "2026-09-02", "tagKey": "team"},
        {"kind": "costs", "start": "2026-09-01", "end": "2026-09-02", "accountId": "not an id"},
        {"kind": "invoices"},
    ):
        assert (await client.post(base, json=bad, headers=admin)).status_code == 422, bad
    owner_sql("DELETE FROM fx_rate WHERE id = ANY(%s::uuid[])", gbp)


async def test_cur_ac4_ac7_recommendation_anomaly_and_budget_exports(
    client: AsyncClient, login, owner_sql
) -> None:
    tenant, admin, connection = await workspace(client, login, owner_sql, country="GH")
    tid = tenant["id"]
    me = (await client.get("/v1/me", headers=admin)).json()
    today = datetime.now(UTC).date()
    # GBP: 0.6 on the anomaly's day, 0.5 today.
    gbp = gbp_rates(owner_sql, me["id"], {today - timedelta(days=3): 0.6, today: 0.5})
    when = datetime(2026, 9, 15, 10, tzinfo=UTC)
    first = recommendation(owner_sql, tenant, "=cmd|' /C calc'!A0", 40, when)
    owner_sql(
        "UPDATE recommendation SET evidence = %s WHERE id = %s",
        json.dumps([{"kind": "state", "value": "available", "sinceDays": 12.5}]),
        first,
    )
    recommendation(owner_sql, tenant, "Old snapshot", 5, when, status="done")
    _, viewer = await member(client, login, owner_sql, tenant, "viewer")
    assert (await client.patch("/v1/me", json={"currency": "GBP"}, headers=viewer)).is_success

    # The admin reads USD: its own amounts again, at 1.
    (line,) = as_dicts(
        await download(
            client, (await export(client, tid, admin, kind="recommendations"))["downloadUrl"], admin
        )
    )
    assert (line["savings_in_usd_month"], line["rate_usd_per_usd"]) == ("40.00", "1.000000")

    # Viewers can export: the list is what they can already see.
    rec = await export(client, tid, viewer, kind="recommendations")
    lines = as_dicts(await download(client, rec["downloadUrl"], viewer))
    assert len(lines) == 1
    line = lines[0]
    assert line["title"] == "'=cmd|' /C calc'!A0"
    assert line["status"] == "new" and line["savings_usd_month"] == "40.00"
    assert line["savings_in_gbp_month"] == "20.00"  # at today's rate (AC7)
    assert line["rate_gbp_per_usd"] == "0.500000"
    # Each row says which rate it used: basis, date and whether estimated (review S2).
    assert (line["rate_basis"], line["rate_date"], line["rate_estimated"]) == (
        "official", today.isoformat(), "false"
    )  # fmt: skip
    assert line["evidence_summary"] == "state: available (sinceDays=12.5)"
    assert line["account_id"] == "111122223333" and line["risk_level"] == "low"
    assert list(line)[-1] == "provider" and line["provider"] == "aws"
    every = await export(client, tid, viewer, kind="recommendations", status="all")
    assert every["rowCount"] == 2

    owner_sql(
        "INSERT INTO anomaly (id, tenant_id, usage_date, "
        "provider_account_id, service_code, service_name, "
        "actual_usd, expected_usd, mad_usd, impact_usd, contributors, note, engine_version) "
        "VALUES (gen_random_uuid(), %s, %s, %s, 'AmazonEC2', 'Amazon EC2', 120, 20, 2, 100, "
        "%s, %s, 'test')",
        tid,
        datetime.now(UTC).date() - timedelta(days=3),
        ACCOUNT,
        json.dumps(
            [
                {
                    "usageType": "BoxUsage:m5.large",
                    "region": "eu-west-2",
                    "actualUsd": 110,
                    "expectedUsd": 10,
                    "impactUsd": 100,
                }
            ]
        ),
        "+ load test",
    )
    anomalies = await export(client, tid, viewer, kind="anomalies", days=30)
    assert anomalies["fileName"].startswith("cloudoptics-anomalies-")
    (row,) = as_dicts(await download(client, anomalies["downloadUrl"], viewer))
    assert row["impact_usd"] == "100.00" and row["deviation_percent"] == "500.0"
    assert row["note"] == "'+ load test"
    assert row["top_usage_types"] == "BoxUsage:m5.large +100.00"
    # At the rate of the anomaly's day (AC7).
    assert (row["impact_in_gbp"], row["rate_gbp_per_usd"]) == ("60.00", "0.600000")
    assert (row["rate_basis"], row["rate_date"], row["rate_estimated"]) == (
        "official", (today - timedelta(days=3)).isoformat(), "false"
    )  # fmt: skip
    assert list(row)[-1] == "provider" and row["provider"] == "aws"
    resolved = await export(client, tid, viewer, kind="anomalies", status="resolved")
    assert resolved["rowCount"] == 0

    r = await client.post(
        f"/v1/tenants/{tid}/budgets", json={"name": "-Company", "amount": 500}, headers=admin
    )
    assert r.status_code == 201, r.text
    budgets = await export(client, tid, viewer, kind="budgets")
    (row,) = as_dicts(await download(client, budgets["downloadUrl"], viewer))
    assert row["name"] == "'-Company" and row["amount"] == "500.00"
    assert row["scope"] == "workspace" and row["currency"] == "USD"
    # The budget stays in its own currency; the reader's beside it at today's rate (AC8).
    assert (row["amount_in_gbp"], row["rate_gbp_per_usd"]) == ("250.00", "0.500000")
    assert (row["rate_basis"], row["rate_date"], row["rate_estimated"]) == (
        "official", today.isoformat(), "false"
    )  # fmt: skip
    assert row["thresholds"].startswith("actual ")
    assert list(row)[-1] == "providers" and row["providers"] == "aws"

    # Each export is written to the audit log.
    log = (await client.get(f"/v1/tenants/{tid}/audit-log", headers=admin)).json()
    created = [e for e in log["entries"] if e["action"] == "export.created"]
    assert len(created) == 6
    assert {e["after"]["kind"] for e in created} == {"recommendations", "anomalies", "budgets"}
    assert connection
    owner_sql("DELETE FROM fx_rate WHERE id = ANY(%s::uuid[])", gbp)


def _quote(rate: str, *, estimated: bool = False) -> book.ViewQuote:
    return book.ViewQuote("NGN", Decimal(rate), date(2026, 9, 1), "official", "manual", estimated)


def test_cur_ac4_converted_cells_fail_closed() -> None:
    """No rate: the converted cell is empty, never 0 and never the USD figure (CUR AC4)."""
    assert service._at(Decimal("12.345"), None) is None
    assert service._at(None, _quote("1600")) is None
    assert service._at(Decimal("12.345"), _quote("2")) == Decimal("24.69")
    assert service.rate_cells(None) == ["", "", "", ""]
    assert service.rate_cells(_quote("1530.25", estimated=True)) == [
        "1530.250000", "official", "2026-09-01", "true"
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (2.675, "2.68"),  # a float through str(), not its binary 2.67499999...
        (Decimal("2.675"), "2.68"),
        (0.125, "0.12"),  # half to even
        (Decimal("0.135"), "0.14"),
        (-0.125, "-0.12"),
        (Decimal("-0.001"), "0.00"),  # no "-0.00"
        (Decimal("-50"), "-50.00"),  # a credit stays a number, never "-5E+1"
        (float("nan"), ""),
    ],
)
def test_cur_ac4_cells_round_once_half_even_from_the_decimal_value(value: Any, text: str) -> None:
    """Review S1: a cell rounds once, half to even, from the decimal value."""
    assert service.cell(value) == text


@pytest.mark.parametrize(
    "value",
    [
        "=1+1", "+1", "-1", "@SUM(A1)", "\t=1", "\r=1", "\n=1",
        "\uff1d1+1", "\uff0b1", "\uff0d1", "\uff20SUM(A1)", "  =1",
    ],
)  # fmt: skip
def test_exports_neutralise_every_formula_start(value: str) -> None:
    """Review N4: the OWASP list (= + - @, tab, CR, LF) and the full-width = + - @."""
    assert service.cell(value) == "'" + value


async def test_exports_belong_to_their_maker_and_workspace(
    client: AsyncClient, login, owner_sql
) -> None:
    tenant, admin, _ = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    mine = await export(client, tid, admin, kind="budgets")
    url = f"/v1/tenants/{tid}/exports/{mine['id']}"

    # Another member of the same workspace cannot see or download it.
    _, colleague = await member(client, login, owner_sql, tenant, "member")
    assert (await client.get(url, headers=colleague)).status_code == 404
    assert (await client.get(f"{url}/download", headers=colleague)).status_code == 404
    listed = (await client.get(f"/v1/tenants/{tid}/exports", headers=colleague)).json()
    assert listed["exports"] == []

    # Someone from another workspace gets nothing, through either workspace's path.
    other, outsider, _ = await workspace(client, login, owner_sql)
    assert (await client.get(url, headers=outsider)).status_code == 404
    assert (await client.get(f"{url}/download", headers=outsider)).status_code == 404
    theirs = f"/v1/tenants/{other['id']}/exports/{mine['id']}"
    assert (await client.get(theirs, headers=outsider)).status_code == 404
    assert (await client.get(f"{theirs}/download", headers=outsider)).status_code == 404
    assert (
        await client.post(f"/v1/tenants/{tid}/exports", json={"kind": "budgets"}, headers=outsider)
    ).status_code == 404

    # The maker sees it; once removed from the workspace, the download stops working.
    listed = (await client.get(f"/v1/tenants/{tid}/exports", headers=admin)).json()
    assert [e["id"] for e in listed["exports"]] == [mine["id"]]
    _, leaver = await member(client, login, owner_sql, tenant, "viewer")
    gone = await export(client, tid, leaver, kind="budgets")
    owner_sql(
        "DELETE FROM membership WHERE tenant_id = %s AND user_id = "
        "(SELECT requested_by FROM export_job WHERE id = %s)",
        tid,
        gone["id"],
    )
    gone_url = f"/v1/tenants/{tid}/exports/{gone['id']}/download"
    assert (await client.get(gone_url, headers=leaver)).status_code == 404


async def test_exports_expire_after_seven_days(client: AsyncClient, login, owner_sql) -> None:
    tenant, admin, _ = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    old = await export(client, tid, admin, kind="budgets")
    fresh = await export(client, tid, admin, kind="budgets")
    created = datetime.fromisoformat(old["createdAt"])
    assert datetime.fromisoformat(old["expiresAt"]) - created == timedelta(days=7)
    owner_sql(
        "UPDATE export_job SET expires_at = now() - interval '1 minute' WHERE id = %s", old["id"]
    )
    url = f"/v1/tenants/{tid}/exports/{old['id']}"
    view = (await client.get(url, headers=admin)).json()
    assert view["status"] == "expired" and view["downloadUrl"] is None
    assert (await client.get(f"{url}/download", headers=admin)).status_code == 410
    listed = (await client.get(f"/v1/tenants/{tid}/exports", headers=admin)).json()
    assert [e["id"] for e in listed["exports"]] == [fresh["id"]]

    # The daily clean-up deletes expired files only, across workspaces.
    assert await jobs.expire(0) >= 1
    assert owner_sql("SELECT count(*) FROM export_job WHERE id = %s", old["id"]) == [(0,)]
    assert (await client.get(url, headers=admin)).status_code == 404
    assert owner_sql("SELECT count(*) FROM export_job WHERE id = %s", fresh["id"]) == [(1,)]


@pytest.fixture
def queued(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Queue mode with a tiny sync limit: exports over one row go to the worker."""
    deferred: list[tuple[str, str]] = []

    async def fake_defer(tenant_id: str, export_id: str) -> None:
        deferred.append((tenant_id, export_id))

    monkeypatch.setattr(jobs, "defer_generate", fake_defer)
    monkeypatch.setattr(service, "SYNC_ROWS", 1)
    monkeypatch.setattr(service, "PROGRESS_EVERY", 1)
    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    return deferred


async def test_large_exports_run_on_the_worker_with_progress(
    client: AsyncClient, login, owner_sql, queued: list[tuple[str, str]], monkeypatch
) -> None:
    tenant, admin, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    for i in range(4):
        cost(owner_sql, tenant, connection, SEP + timedelta(days=i), 10 + i)
    body = {"kind": "costs", "start": "2026-09-01", "end": "2026-09-30", "granularity": "day"}
    r = await client.post(f"/v1/tenants/{tid}/exports", json=body, headers=admin)
    assert r.status_code == 202, r.text
    job = r.json()
    assert job["status"] == "queued" and job["progress"] == 0 and job["downloadUrl"] is None
    assert queued == [(tid, job["id"])]
    url = f"/v1/tenants/{tid}/exports/{job['id']}"
    assert (await client.get(f"{url}/download", headers=admin)).status_code == 409

    seen: list[int] = []
    real_build = service.build

    async def watched(session, tenant_id, spec, **kwargs):  # type: ignore[no-untyped-def]
        progress = kwargs["progress"]

        async def spy(share: float) -> None:
            await progress(share)
            seen.append((await client.get(url, headers=admin)).json()["progress"])

        return await real_build(session, tenant_id, spec, **{**kwargs, "progress": spy})

    monkeypatch.setattr(service, "build", watched)
    # The file is in the currency the export was asked in, even if the reader has since
    # switched (CUR AC4).
    assert (await client.patch("/v1/me", json={"currency": "GBP"}, headers=admin)).is_success
    assert await jobs.generate(tid, job["id"]) == "succeeded"
    assert seen == [27, 50, 72, 95]  # committed as it goes, so the app can show it
    done = (await client.get(url, headers=admin)).json()
    assert done["status"] == "succeeded" and done["progress"] == 100 and done["rowCount"] == 4
    lines = as_dicts(await download(client, done["downloadUrl"], admin))
    assert [r["amortised_cost_usd"] for r in lines] == ["10.00", "11.00", "12.00", "13.00"]
    assert [r["amortised_cost_in_usd"] for r in lines] == ["10.00", "11.00", "12.00", "13.00"]
    # Running it again (a retry) changes nothing.
    assert await jobs.generate(tid, job["id"]) == "succeeded"

    # Too big to keep: the export fails with a reason the user can act on.
    monkeypatch.setattr(service, "build", real_build)
    monkeypatch.setattr(service, "MAX_BYTES", 10)
    r = await client.post(f"/v1/tenants/{tid}/exports", json=body, headers=admin)
    failed_id = r.json()["id"]
    assert await jobs.generate(tid, failed_id) == "failed"
    failed = (await client.get(f"/v1/tenants/{tid}/exports/{failed_id}", headers=admin)).json()
    assert failed["status"] == "failed" and "too large" in failed["error"]

    # Any other error is logged and shown plainly.
    async def broken(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise RuntimeError("boom")

    monkeypatch.setattr(service, "build", broken)
    r = await client.post(f"/v1/tenants/{tid}/exports", json=body, headers=admin)
    assert await jobs.generate(tid, r.json()["id"]) == "failed"
    failed = (await client.get(f"/v1/tenants/{tid}/exports/{r.json()['id']}", headers=admin)).json()
    assert failed["error"].startswith("The export failed.")

    # Queued before the request committed: the job tries again.
    with pytest.raises(jobs.ExportNotCommittedError):
        await jobs.generate(tid, str(uuid.uuid4()))


async def test_exports_are_rate_limited_and_capped(
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    tenant, admin, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    cost(owner_sql, tenant, connection, SEP, 10)
    cost(owner_sql, tenant, connection, SEP, 3, service_code="AmazonS3")
    base = f"/v1/tenants/{tid}/exports"
    body = {"kind": "costs", "start": "2026-09-01", "end": "2026-09-30"}

    monkeypatch.setattr(service, "MAX_ROWS", 1)
    r = await client.post(base, json=body, headers=admin)
    assert r.status_code == 422 and r.json()["code"] == "export_too_large"
    # Too large even when the count passed (a sync export checks as it writes).
    monkeypatch.setattr(service, "MAX_BYTES", 10)
    monkeypatch.setattr(service, "MAX_ROWS", 10)
    r = await client.post(base, json=body, headers=admin)
    assert r.status_code == 422 and "too large" in r.json()["title"]
    monkeypatch.setattr(service, "MAX_BYTES", 50 * 1024 * 1024)

    for _ in range(export_routes.EXPORTS_PER_HOUR):
        assert (await client.post(base, json=body, headers=admin)).status_code == 201
    r = await client.post(base, json=body, headers=admin)
    assert r.status_code == 429 and r.json()["code"] == "rate_limited"
    assert 1 <= int(r.headers["retry-after"]) <= 3600
    # The limit is per person: a colleague can still export.
    _, colleague = await member(client, login, owner_sql, tenant, "viewer")
    assert (await client.post(base, json=body, headers=colleague)).status_code == 201


async def test_exports_say_which_cloud_each_row_is_from(
    client: AsyncClient, login, owner_sql
) -> None:
    """A workspace with AWS and Google Cloud: the provider column (last, so the other columns
    keep their places) tells the rows apart, and a budget lists the clouds it covers."""
    tenant, admin, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    cost(owner_sql, tenant, connection, SEP, 10)
    owner_sql(
        "INSERT INTO cost_daily (tenant_id, connection_id, provider, usage_date, billing_period, "
        "provider_account_id, service_code, service_name, service_category, region_id, "
        "usage_type, charge_category, billed_cost_usd, effective_cost_usd, net_cost_usd, "
        "data_version) VALUES (%s, %s, 'gcp', %s, %s, 'abuja-billing', 'Compute Engine', "
        "'Compute Engine', 'Compute', 'europe-west2', 'N2 Core', 'Usage', 4, 4, 4, 'v1')",
        tid,
        connection,
        SEP,
        SEP,
    )
    done = await export(client, tid, admin, kind="costs", start="2026-09-01", end="2026-09-30")
    header, *rows = rows_of(await download(client, done["downloadUrl"], admin))
    assert header[-1] == "provider" and header[:2] == ["period_start", "period_end"]
    assert sorted((r[2], r[-1]) for r in rows) == [
        ("AmazonEC2", "aws"),
        ("Compute Engine", "gcp"),
    ]
    r = await client.post(
        f"/v1/tenants/{tid}/budgets",
        json={
            "name": "Payments",
            "amount": 100,
            "scope": {"type": "accounts", "accounts": [ACCOUNT]},
        },
        headers=admin,
    )
    assert r.status_code == 201, r.text
    budgets = await export(client, tid, admin, kind="budgets")
    (row,) = as_dicts(await download(client, budgets["downloadUrl"], admin))
    assert row["providers"] == "aws"


#: What the costs export's API description says about billed cost by tag (FIXTURE-TAGS).
BILLED_BY_TAG_NOTE = (
    "Billed cost by tag: AWS bills usage that a Savings Plan covers at its on-demand price and "
    "offsets it with Savings Plan negation lines for the same amount; the Savings Plan's own fee "
    "is billed on separate lines. If the negation lines carry the usage's tags, that usage nets "
    "to zero under its tag. If they carry none, the tag shows the full on-demand price and the "
    "negative offset is on the untagged row. Amortised cost by tag and the totals are the same "
    "either way."
)
#: The default fixture bill's costs by ``user_app`` with each SavingsPlanNegation carrying the
#: covered instance's tags (``shared``, the fixture's default): tag -> (amortised, billed).
SHARED_BY_APP = {
    "payments": ("432.00", "432.00"),
    "": ("411.75", "542.39"),
    "ledger": ("311.76", "311.76"),
    "web": ("130.64", "0.00"),
    "reports": ("79.92", "79.92"),
    "edge": ("79.20", "79.20"),
    "api": ("78.62", "78.62"),
    "db": ("65.45", "65.45"),
}
#: The Savings-Plan-covered m5.xlarge (``app=web``) on demand: 0.252 USD an hour, 24 hours for
#: the 30 days of September (its amortised cost is 72 % of that: 130.64).
WEB_ON_DEMAND = Decimal("181.44")


async def _september_export(
    client: AsyncClient, login: Any, owner_sql: Any, negation_tags: str, **spec: Any
) -> list[dict[str, str]]:
    """The default fixture bill for September, through the aggregator and the store, exported
    by the ``user_app`` tag (and ``spec``): the CSV rows."""
    tenant, conn, headers = await connected(client, login, owner_sql)
    agg = aggregate(generate(BillingPeriod(2026, 9), negation_tags=negation_tags).table)
    manifest = Manifest(
        key="cloudoptics/metadata/2026-09/m.json",
        billing_period=SEP,
        export_version="v1",
        data_keys=(),
        num_rows=None,
    )
    loaded = LoadedExport(
        manifest,
        files=[],
        checks=[],
        rows=agg.finish(),
        resource_rows=agg.resource_rows(),
        split_rows=agg.split_rows(),
        tag_sets=agg.tag_sets,
        accounts={},
    )
    await _store(tenant, conn, loaded)
    done = await export(
        client,
        tenant,
        headers,
        kind="costs",
        start="2026-09-01",
        end="2026-09-30",
        tagKey="user_app",
        **spec,
    )
    assert done["status"] == "succeeded", done
    return as_dicts(await download(client, done["downloadUrl"], headers))


async def _billed_by_app(
    client: AsyncClient, login: Any, owner_sql: Any, negation_tags: str
) -> dict[str, tuple[str, str]]:
    """tag -> (amortised_cost_usd, billed_cost_usd), September by ``user_app``."""
    rows = await _september_export(client, login, owner_sql, negation_tags, groupBy=["tag"])
    by_app = {r["tag:user_app"]: (r["amortised_cost_usd"], r["billed_cost_usd"]) for r in rows}
    assert len(by_app) == len(rows)
    return by_app


def _total(by_app: dict[str, tuple[str, str]], column: int) -> Decimal:
    return sum((Decimal(v[column]) for v in by_app.values()), Decimal(0))


async def test_billed_cost_by_tag_with_and_without_tags_on_savings_plan_negations(
    client: AsyncClient, login, owner_sql
) -> None:
    """The costs export grouped by tag, on both shapes of a SavingsPlanNegation line. AWS does
    not document whether a negation line carries the covered resource's tags (FIXTURE-TAGS;
    the fixture's default keeps them when the group shares them, ``none`` drops them, as
    third-party reports describe real bills). Amortised cost is the same tag by tag either way
    and the totals of both money columns are equal. Billed (unblended) cost differs: with
    tags, the covered instance's tag nets to 0.00; without, it shows its full on-demand cost
    and the untagged row carries the negation. The export's API description says so."""
    shared = await _billed_by_app(client, login, owner_sql, "shared")
    none = await _billed_by_app(client, login, owner_sql, "none")

    assert {k: v[0] for k, v in none.items()} == {k: v[0] for k, v in shared.items()}
    # The totals of both money columns are equal between the shapes.
    assert _total(none, 0) == _total(shared, 0) == Decimal("1589.34")
    assert _total(none, 1) == _total(shared, 1) == Decimal("1589.34")

    assert shared == SHARED_BY_APP
    assert shared["web"] == ("130.64", "0.00")
    assert none == {**SHARED_BY_APP, "web": ("130.64", "181.44"), "": ("411.75", "360.95")}
    moved = Decimal(none["web"][1]) - Decimal(shared["web"][1])
    assert moved == Decimal(shared[""][1]) - Decimal(none[""][1]) == WEB_ON_DEMAND

    r = await client.get("/openapi.json")
    assert r.status_code == 200
    described = r.json()["components"]["schemas"]["CostsExport"]["description"]
    assert BILLED_BY_TAG_NOTE in " ".join(described.split())


async def test_billed_cost_by_tag_and_service_puts_the_whole_offset_on_the_untagged_usage(
    client: AsyncClient, login, owner_sql
) -> None:
    """Grouped by service as well as tag (review of #248, B1), the Savings Plan's fee is on its
    own ``ComputeSavingsPlans`` row, so no row shows the plan's discount. Without tags on the
    negation lines, the untagged ``AmazonEC2`` row takes the whole negative offset (the covered
    instance's on-demand cost) and the instance's tag shows that cost; with them, the tag nets
    to zero. Only those two cells change; amortised cost is the same in every cell. By day,
    summed over September (sums of rounded days)."""
    cells: dict[str, dict[tuple[str, str], tuple[Decimal, Decimal]]] = {}
    for shape in ("shared", "none"):
        rows = await _september_export(
            client, login, owner_sql, shape, groupBy=["tag", "service"], granularity="day"
        )
        sums: dict[tuple[str, str], tuple[Decimal, Decimal]] = {}
        for r in rows:
            key = (r["service_code"], r["tag:user_app"])
            a, b = sums.get(key, (Decimal(0), Decimal(0)))
            sums[key] = (a + Decimal(r["amortised_cost_usd"]), b + Decimal(r["billed_cost_usd"]))
        cells[shape] = sums
    shared, none = cells["shared"], cells["none"]
    assert {k: v[0] for k, v in none.items()} == {k: v[0] for k, v in shared.items()}
    assert {k for k in none if none[k] != shared[k]} == {("AmazonEC2", "web"), ("AmazonEC2", "")}
    assert shared[("AmazonEC2", "web")] == (Decimal("130.50"), Decimal("0.00"))
    assert none[("AmazonEC2", "web")] == (Decimal("130.50"), Decimal("181.50"))
    assert shared[("AmazonEC2", "")] == (Decimal("393.64"), Decimal("393.64"))
    assert none[("AmazonEC2", "")] == (Decimal("393.64"), Decimal("212.19"))
    fee = (Decimal("14.40"), Decimal("145.20"))
    assert shared[("ComputeSavingsPlans", "")] == none[("ComputeSavingsPlans", "")] == fee
