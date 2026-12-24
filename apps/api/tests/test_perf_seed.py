"""The load-test seeder (ADR-028 §3): realistic, deterministic, inside its workspaces, written
through the ingestion tables, and refusing databases that are not on this machine."""

from __future__ import annotations

import json
import re
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import date
from decimal import Decimal
from typing import Any

import psycopg
import pytest

from cloudoptics.ingestion.aggregate import ACCOUNT_ID, tag_hash
from cloudoptics.perf import seed as s
from cloudoptics.perf import workload

TODAY = date(2026, 12, 24)


def ws(tier: str, index: int = 0, seed: int = 7, credits: bool = False) -> s.Workspace:
    t = next(x for x in (*workload.tiers(), workload.xl_tier()) if x.name == tier)
    return s.Workspace(seed, index, t, credits)


# --- the plan and the lines (no database) ---------------------------------------------------------


def test_3a_2_plan_follows_the_workload_model() -> None:
    full = s.plan(7)
    counts = Counter(w.tier.name for w in full)
    assert counts == {"t1": 48, "t2": 48, "t3": 48, "t4": 48, "t5": 48, "xl": 1}
    scaled = Counter(w.tier.name for w in s.plan(7, scale=0.05, xl=2))
    assert scaled == {"t1": 2, "t2": 2, "t3": 2, "t4": 2, "t5": 2, "xl": 2}
    # A tiny scale keeps one of each tier; zero keeps none.
    assert Counter(w.tier.name for w in s.plan(7, scale=0.001, xl=0))["t3"] == 1
    assert s.plan(7, scale=0, xl=1)[0].tier.name == "xl"
    with pytest.raises(ValueError):
        s.plan(7, scale=-1)


def test_plan_is_fixed_by_the_seed() -> None:
    a, b, c = s.plan(7, scale=0.05), s.plan(7, scale=0.05), s.plan(8, scale=0.05)
    assert [(w.tenant_id, w.accounts, w.credits) for w in a] == [
        (w.tenant_id, w.accounts, w.credits) for w in b
    ]
    assert {w.tenant_id for w in a}.isdisjoint({w.tenant_id for w in c})
    assert s.lines(a[4]) == s.lines(b[4])
    assert s.lines(a[4]) != s.lines(c[4])


def test_3a_2_each_workspace_has_exactly_its_tiers_daily_lines() -> None:
    for tier in ("t1", "t3", "t5"):
        w = ws(tier, credits=True)
        rows = s.lines(w)
        daily = [ln for ln in rows if ln.cadence == "daily"]
        assert len(daily) == w.tier.lines_per_day
        # Every line is a distinct cost_daily key (day x account x service x region x usage
        # type x charge category x tag set), as the bill load aggregates them.
        assert len({ln.key for ln in rows}) == len(rows)
        assert {ln.cadence for ln in rows} == {"daily", "monthly"}


def test_amounts_add_up_to_the_tiers_monthly_spend() -> None:
    for tier in ("t1", "t2", "t3", "t4", "t5", "xl"):
        w = ws(tier)
        rows = s.lines(w)
        before_credits = sum(
            ln.base_usd * (30.4 if ln.cadence == "daily" else 1)
            for ln in rows
            if ln.charge_category != "Credit"
        )
        assert before_credits == pytest.approx(w.tier.spend_usd_month, rel=0.01), tier


def test_lines_look_like_a_focus_bill() -> None:
    w = ws("t5", credits=True)
    rows = s.lines(w)
    cats = Counter(ln.charge_category for ln in rows)
    assert cats["Usage"] > 0.9 * len(rows)
    assert cats["Tax"] == 1 and cats["Purchase"] == 1 and cats["Credit"] >= 1
    assert set(cats) <= s.CHARGE_CATEGORIES
    for ln in rows:
        assert ACCOUNT_ID.fullmatch(ln.account)
        assert ln.account in w.accounts
        assert ln.tag_hash == tag_hash(list(ln.tags))[0]
        if ln.charge_category == "Credit":
            assert ln.base_usd < 0
        else:
            assert ln.base_usd >= 0
    # The bill load's service categories (focus.py), "Other" for the rest.
    assert {ln.service_category for ln in rows if ln.service_code == "AmazonEC2"} == {"Compute"}
    # A few lines carry most of the cost, as on a real bill.
    usage = sorted((ln.base_usd for ln in rows if ln.charge_category == "Usage"), reverse=True)
    assert sum(usage[: len(usage) // 10]) > 0.4 * sum(usage)
    # Monthly charges (billed on the 1st): support, hosted zones, tax.
    assert {ln.service_code for ln in rows if ln.cadence == "monthly"} == {
        "AWSSupportBusiness", "AmazonRoute53", "AWSTax",
    }  # fmt: skip


def test_months_cover_13_months_through_today() -> None:
    starts = s.month_starts(TODAY)
    assert len(starts) == workload.MONTHS
    assert starts[0] == date(2025, 12, 1) and starts[-1] == date(2026, 12, 1)
    assert s.month_starts(date(2027, 1, 1))[-1] == date(2027, 1, 1)
    assert s.month_end(date(2027, 2, 1)) == date(2027, 2, 28)
    assert s.trend(12, 13) == 1.0 and s.trend(0, 13) < s.trend(1, 13) < 1.0


def test_size_estimate_counts_every_day_of_13_months() -> None:
    w = ws("t3")
    days = (TODAY - date(2025, 12, 1)).days + 1
    assert s.estimated_rows([w], TODAY) == w.tier.lines_per_day * days + 3 * 13


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u:p@localhost:5432/db",
        "postgresql+psycopg://u:p@127.0.0.1/db",
        "postgresql://u:p@[::1]:5432/db",
    ],
)
def test_local_databases_are_allowed(url: str) -> None:
    s.check_target(url, None)


def test_3a_2_refuses_a_database_that_is_not_local_unless_named() -> None:
    url = "postgresql://doadmin:x@db-postgresql-lon1-1.b.db.ondigitalocean.com:25060/cloudoptics"
    with pytest.raises(s.RefusedError):
        s.check_target(url, None)
    with pytest.raises(s.RefusedError):
        s.check_target(url, "db-postgresql-lon1-2.b.db.ondigitalocean.com")
    with pytest.raises(s.RefusedError):  # a prefix is not the host
        s.check_target(url, "db-postgresql-lon1-1")
    assert s.check_target(url, "db-postgresql-lon1-1.b.db.ondigitalocean.com")


def test_main_refuses_before_connecting() -> None:
    with pytest.raises(s.RefusedError):
        s.main(["--database-url", "postgresql://u:p@staging.example.com/db", "--dry-run"])


def test_dry_run_writes_only_the_manifest(tmp_path: Any, capsys: Any) -> None:
    out = tmp_path / "m.json"
    url = "postgresql://nobody:x@localhost:1/none"  # nothing listens: a write would fail
    args = ["--database-url", url, "--scale", "0.05", "--manifest", str(out), "--dry-run"]
    assert s.main(args) == 0
    assert "11 workspaces" in capsys.readouterr().out
    entries = json.loads(out.read_text())
    assert entries[0]["emails"][0].endswith("@example.com")
    assert {e["tier"] for e in entries} == {"t1", "t2", "t3", "t4", "t5", "xl"}


def test_max_rows_refuses_a_seed_too_big() -> None:
    url = "postgresql://nobody:x@localhost:1/none"
    with pytest.raises(s.RefusedError):
        s.main(["--database-url", url, "--max-rows", "10"])


# --- same columns as the bill load ----------------------------------------------------------------


class _Recorder:
    def __init__(self) -> None:
        self.sql: list[str] = []

    async def execute(self, statement: Any, params: Any = None) -> None:
        self.sql.append(str(statement))


def _insert_columns(sql: str, table: str) -> list[str] | None:
    m = re.search(rf"INSERT INTO {table} \(([^)]*)\)", sql)
    return [c.strip() for c in m.group(1).split(",")] if m else None


async def test_seed_writes_the_same_columns_as_the_bill_load(monkeypatch: Any) -> None:
    """The seeder's INSERTs name every column ``ingestion/service.py _store`` writes, so a new
    column there fails this test until the seeder writes it too."""
    from cloudoptics.ingestion import service

    async def no_event(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(service.funnel, "emit", no_event)
    from cloudoptics.ingestion.aggregate import DailyCost
    from cloudoptics.ingestion.pipeline import LoadedExport, LoadedFile
    from cloudoptics.ingestion.source import Manifest

    row = DailyCost(
        TODAY, "123456789012", "AmazonEC2", "Amazon EC2", "Compute", "eu-west-2", "BoxUsage",
        "Usage", None, Decimal(1), Decimal(1), Decimal(1), None, None,
    )  # fmt: skip
    loaded = LoadedExport(
        Manifest("k", TODAY.replace(day=1), "v1", ("d",), 1),
        [LoadedFile("d", "0" * 64, 1, 1)],
        [],
        rows=[row],
        tag_sets={b"h": {"a": "b"}},
        accounts={"123456789012": "prod"},
    )
    conn = type("C", (), {"id": uuid.uuid4(), "provider": "aws", "aws_account_id": "1",
                          "account_type": "management"})()  # fmt: skip
    rec = _Recorder()
    await service._store(rec, uuid.uuid4(), conn, loaded)  # type: ignore[arg-type]
    store = "\n".join(rec.sql)
    pairs = {
        "cost_daily": s.INSERT_COST_DAILY,
        "ingest_batch": s.INSERT_BATCH,
        "billing_file": s.INSERT_FILE,
        "tag_set": s.INSERT_TAG_SET,
        "cloud_account": s.INSERT_ACCOUNT,
    }
    for table, ours in pairs.items():
        theirs = _insert_columns(store, table)
        assert theirs is not None, table
        assert _insert_columns(" ".join(ours.split()), table) == theirs, table


# --- writing (database) ---------------------------------------------------------------------------


@pytest.fixture
def app_conn(database: dict[str, str]) -> Iterator[psycopg.Connection[Any]]:
    url = database["app"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, autocommit=True) as conn:
        yield conn


def _scoped(conn: psycopg.Connection[Any], tenant: uuid.UUID, sql: str) -> list[Any]:
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(s.SCOPE, {"t": str(tenant)})
        return cur.execute(sql).fetchall()  # type: ignore[arg-type]


def test_3a_2_seed_writes_13_months_into_the_ingestion_tables(
    app_conn: psycopg.Connection[Any], owner_sql: Callable[..., list[tuple[Any, ...]]]
) -> None:
    w = ws("t2", index=901, seed=101, credits=True)
    result = s.seed(app_conn, [w], TODAY)
    assert [x.tenant_id for x in result.seeded] == [w.tenant_id]
    days = (TODAY - date(2025, 12, 1)).days + 1
    monthly = sum(1 for ln in s.lines(w) if ln.cadence == "monthly")
    assert monthly == 2  # hosted zones and tax; support starts at t3
    assert result.rows == w.tier.lines_per_day * days + monthly * 13

    t = w.tenant_id
    per_month = _scoped(
        app_conn,
        t,
        "SELECT billing_period, count(DISTINCT usage_date), sum(effective_cost_usd) "
        "FROM cost_daily GROUP BY 1 ORDER BY 1",
    )
    assert [r[0] for r in per_month] == s.month_starts(TODAY)
    assert per_month[-1][1] == 24  # 1 to 24 December
    assert all(r[1] >= 28 for r in per_month[:-1])
    full = per_month[-2]  # November 2026, a whole month at the latest prices
    spend = float(w.tier.spend_usd_month) * (1 - s.CREDIT_SHARE * 0.9)
    assert float(full[2]) == pytest.approx(spend, rel=0.25)
    batches = _scoped(app_conn, t, "SELECT status, count(*) FROM ingest_batch GROUP BY 1")
    assert batches == [("succeeded", 13)]
    files = _scoped(app_conn, t, "SELECT count(*) FROM billing_file WHERE status = 'aggregated'")
    assert files == [(13,)]
    accounts = _scoped(app_conn, t, "SELECT count(*) FROM cloud_account")
    assert accounts == [(w.tier.accounts,)]
    checks = _scoped(app_conn, t, "SELECT count(*) FROM cost_reconciliation WHERE status = 'ok'")
    assert checks == [(13,)]
    recs = _scoped(app_conn, t, "SELECT count(*) FROM recommendation")
    assert recs == [(w.tier.open_recommendations,)]
    assert _scoped(app_conn, t, "SELECT count(*) FROM credit_balance") == [(1,)]
    # No job ever calls AWS for the seeded connection, and no email goes out.
    conn = _scoped(app_conn, t, "SELECT status, cur_bucket FROM cloud_connection")
    assert conn == [("disconnected", None)]
    # Its External ID is encrypted like the app's own (the re-encryption job can rewrite it,
    # and the setup page can read it), for this workspace only.
    from cryptography.exceptions import InvalidTag

    from cloudoptics.connectors import crypto

    [(stored,)] = _scoped(app_conn, t, "SELECT external_id_enc FROM cloud_connection")
    assert crypto.get_encryptor().decrypt(bytes(stored), t) == s.external_id(w)
    with pytest.raises(InvalidTag):  # the local key binds it to the workspace (AES-GCM AAD)
        crypto.get_encryptor().decrypt(bytes(stored), uuid.uuid4())
    prefs = _scoped(app_conn, t, "SELECT kind, email FROM notification_preference ORDER BY 1")
    assert prefs == [("anomaly_alert", False), ("weekly_digest", False)]
    # Members sign in through the dev subject that /v1/dev/token gives the email.
    members = owner_sql(
        "SELECT u.auth_subject, m.role FROM membership m JOIN app_user u ON u.id = m.user_id "
        "WHERE m.tenant_id = %s ORDER BY u.email",
        t,
    )
    assert members[0] == (f"dev|{w.users[0]}", "admin")
    assert len(members) == w.tier.users


CHECKSUM = (
    "SELECT md5(string_agg(usage_date || provider_account_id || coalesce(usage_type, '') || "
    "charge_category || billed_cost_usd || effective_cost_usd, ',' ORDER BY usage_date, "
    "provider_account_id, service_code, usage_type, charge_category, tag_set_hash)), count(*) "
    "FROM cost_daily"
)


def test_seed_is_deterministic_and_reruns_skip_existing_workspaces(
    app_conn: psycopg.Connection[Any], database: dict[str, str]
) -> None:
    w = ws("t1", index=902, seed=102)
    first = s.seed(app_conn, [w], TODAY)
    before = _scoped(app_conn, w.tenant_id, CHECKSUM)
    again = s.seed(app_conn, [w], TODAY)
    assert again.skipped == [w] and again.rows == 0
    assert _scoped(app_conn, w.tenant_id, CHECKSUM) == before
    # Deleted and written again from the same seed: the same rows, to the cent.
    url = database["owner"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, autocommit=True) as owner:
        assert s.purge(owner, [w]) == 1
    assert _scoped(app_conn, w.tenant_id, CHECKSUM)[0][1] == 0
    second = s.seed(app_conn, [w], TODAY)
    assert second.rows == first.rows
    assert _scoped(app_conn, w.tenant_id, CHECKSUM) == before


def test_3a_2_seeded_rows_stay_inside_their_workspace(app_conn: psycopg.Connection[Any]) -> None:
    a, b = ws("t1", index=903, seed=103), ws("t1", index=904, seed=103)
    s.seed(app_conn, [a, b], TODAY)
    for mine, other in ((a, b), (b, a)):
        with app_conn.transaction(), app_conn.cursor() as cur:
            cur.execute(s.SCOPE, {"t": str(mine.tenant_id)})
            theirs = cur.execute(
                "SELECT count(*) FROM cost_daily WHERE tenant_id = %(o)s", {"o": other.tenant_id}
            ).fetchone()
            seen = cur.execute("SELECT count(DISTINCT tenant_id) FROM cost_daily").fetchone()
        assert theirs == (0,)
        assert seen == (1,)


def test_purge_deletes_only_the_seeded_workspaces(
    database: dict[str, str], owner_sql: Callable[..., list[tuple[Any, ...]]]
) -> None:
    url = database["owner"].replace("postgresql+psycopg://", "postgresql://")
    keep, drop = ws("t1", index=905, seed=104), ws("t1", index=906, seed=104)
    with psycopg.connect(url, autocommit=True) as owner:
        s.seed(owner, [keep, drop], TODAY)
        assert s.purge(owner, [drop]) == 1
    left = owner_sql("SELECT id FROM tenant WHERE id IN (%s, %s)", keep.tenant_id, drop.tenant_id)
    assert left == [(keep.tenant_id,)]
    assert owner_sql("SELECT count(*) FROM cost_daily WHERE tenant_id = %s", drop.tenant_id) == [
        (0,)
    ]
    # A workspace whose name is not the seeder's (renamed, or never seeded) is never deleted.
    owner_sql("UPDATE tenant SET name = 'Renamed by a person' WHERE id = %s", keep.tenant_id)
    with psycopg.connect(url, autocommit=True) as owner:
        assert s.purge(owner, [keep]) == 0
    assert owner_sql("SELECT count(*) FROM tenant WHERE id = %s", keep.tenant_id) == [(1,)]


def test_member_email_must_have_signed_in(app_conn: psycopg.Connection[Any]) -> None:
    w = ws("t1", index=907, seed=105)
    with pytest.raises(s.RefusedError):
        s.seed(app_conn, [w], TODAY, users=False, members=["nobody-yet@example.com"])


async def test_3a_2_the_overview_reads_13_months_of_seeded_bills(
    client: Any, app_conn: psycopg.Connection[Any]
) -> None:
    from datetime import UTC, datetime

    today = datetime.now(UTC).date()
    w = ws("t1", index=908, seed=106)
    s.seed(app_conn, [w], today)
    r = await client.post("/v1/dev/token", json={"email": w.users[0], "name": "Load Test"})
    headers = {"Authorization": f"Bearer {r.json()['accessToken']}"}
    base = f"/v1/tenants/{w.tenant_id}"
    summary = (await client.get(f"{base}/costs/summary", headers=headers)).json()
    assert summary["status"] == "ready"
    assert summary["dataThrough"] == today.isoformat()
    assert summary["monthToDate"]["effective"] > 0
    months = (await client.get(f"{base}/costs/months", headers=headers)).json()["months"]
    assert len(months) == workload.MONTHS
    for _, path, _ in workload.OVERVIEW:
        url = path if path.startswith("/v1/") else base + path
        assert (await client.get(url, headers=headers)).status_code == 200, path
