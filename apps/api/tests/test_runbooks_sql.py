"""docs/11g RB-27 to RB-34, the runbooks RB-07 listed: what they tell an operator to run works.

- Every SQL block runs as written, as the role its first line names (``app role`` or ``owner``),
  on seeded data, inside a read-only transaction (no block writes), and returns the columns
  and rows the runbook says.
- Every app-role block also runs through §4.1's worker-console code, taken from the doc text,
  as one ``execute``, and prints every statement's columns and rows (review #259 B1: a block
  that starts with ``set_config`` printed only that value).
- The console snippets run as written against the same database: P6 and K3 queue their jobs
  once each, E2 prints Postmark's status and never the token, A3 never prints a secret.
- Every setting, switch, GitHub name, task, code constant and log line the runbooks name
  exists in the code, and every threshold they state is the code's value (review #259 S3).

The database is this module's own: migrated to head, then handed to a NOSUPERUSER NOBYPASSRLS
owner, as on the managed cluster, where ``doadmin`` owns the tables and FORCE row-level
security binds it too. ``audit_platform_owner`` is created as migration 0037 creates it there,
for the table's owner.
"""

from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import re
import secrets
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from alembic import command
from alembic.config import Config
from conftest import ADMIN_URL, API_DIR, APP_PASSWORD, _with_db
from psycopg import sql
from test_cur_migration import OWN_ALL

from cloudoptics.fx import stale
from cloudoptics.platform.settings import Settings

ROOT = API_DIR.parents[1]
RUNBOOKS = ROOT / "docs" / "11g_runbooks_and_operational_readiness.md"
SRC = API_DIR / "src" / "cloudoptics"
NEW = [f"RB-{n}" for n in range(27, 35)]

HEADER = re.compile(r"^-- (?P<label>[A-Z]\d+) \((?P<role>app role|owner)\): ")
SNIPPET = re.compile(r"python - <<'PY'\n(?P<code>.*?)\nPY\n", re.S)
SNIPPET_HEADER = re.compile(r"^# (?P<label>[A-Z]\d+): ")


def section() -> str:
    """RB-27 to RB-34, as one text: from RB-27's heading to the next part's heading."""
    text = RUNBOOKS.read_text(encoding="utf-8")
    start = text.index("### RB-27: ")
    return text[start : text.index("\n## ", start)]


def runbook(rb: str) -> str:
    text = section()
    start = text.index(f"### {rb}: ")
    end = text.find("\n### ", start + 1)
    return text[start : end if end > 0 else len(text)]


def sql_blocks() -> dict[str, tuple[str, str]]:
    """Label -> (role, SQL) for every SQL block of the new runbooks."""
    out: dict[str, tuple[str, str]] = {}
    for block in re.findall(r"```sql\n(.*?)```", section(), flags=re.S):
        head = HEADER.match(block)
        assert head, f"an SQL block without its '-- <label> (<role>): ' line: {block[:60]!r}"
        assert head["label"] not in out, head["label"]
        out[head["label"]] = (head["role"], block)
    return out


def snippets() -> dict[str, str]:
    """Label -> Python code of every worker-console snippet of the new runbooks."""
    out: dict[str, str] = {}
    for found in SNIPPET.finditer(section()):
        code = found["code"]
        head = SNIPPET_HEADER.match(code)
        assert head, f"a snippet without its '# <label>: ' line: {code[:60]!r}"
        out[head["label"]] = code
    return out


def statements(block: str) -> list[str]:
    return [s.strip() for s in re.split(r";\s*(?:\n|$)", block) if s.strip()]


#: Where §4.1's worker-console code takes the block: the line ``SELECT 1;`` alone.
TEMPLATE_SLOT = '\nQUERY = """\nSELECT 1;\n"""\n'


def console_template() -> str:
    """§4.1's worker-console code for the runbooks' SQL, as the doc writes it."""
    text = RUNBOOKS.read_text(encoding="utf-8")
    part = text[text.index("### 4.1 Access and handles") : text.index("### 4.2 ")]
    after = part[part.index("**Shell in a running component**") :]
    found = SNIPPET.search(after)
    assert found, "§4.1 has no worker-console code"
    code = found["code"]
    assert code.count(TEMPLATE_SLOT) == 1, "§4.1's code takes the block in place of SELECT 1;"
    return code


# --- the database, as on the managed cluster ---------------------------------------------------


@dataclass(frozen=True)
class Seeded:
    name: str
    owner: str  # conninfo of the plain owner
    app: str  # conninfo of the app role
    owner_role: str
    tenant: str
    other: str
    connection: str
    lagos_today: date
    rate_date: date


AUDIT_PLATFORM_OWNER = (
    "DROP POLICY audit_platform_owner ON audit_log; "
    "CREATE POLICY audit_platform_owner ON audit_log FOR SELECT TO {} USING (tenant_id IS NULL)"
)
CONNECTION = (
    "INSERT INTO cloud_connection (id, tenant_id, provider, provider_account_id, account_type, "
    "role_arn, external_id_enc, stack_name, status, health, last_validated_at) VALUES (%s, %s, "
    "'aws', %s, 'standalone', 'arn:aws:iam::111122223333:role/test', '\\x00', 'stack', "
    "'healthy', 'healthy', now() - %s::interval)"
)
JOB = (
    "INSERT INTO procrastinate_jobs (queue_name, task_name, args, status) "
    "VALUES (%s, %s, %s, 'todo') RETURNING id"
)


def _job(conn: psycopg.Connection[Any], task: str, args: dict[str, Any], end: str) -> int:
    """A job queued, started and ended with ``end``, so the queue's own triggers write its
    events (deferred, started, then failed or succeeded)."""
    row = conn.execute(JOB, (task.split(":")[0], task, json.dumps(args))).fetchone()
    assert row is not None
    job_id = int(row[0])
    conn.execute("UPDATE procrastinate_jobs SET status = 'doing' WHERE id = %s", (job_id,))
    conn.execute(
        "UPDATE procrastinate_jobs SET status = %s, attempts = 1 WHERE id = %s", (end, job_id)
    )
    return job_id


def _seed(conn: psycopg.Connection[Any], tenant: str, other: str, connection: str) -> date:
    """What the runbooks look at, in two workspaces. Returns the stale rate's date."""
    for t, name in ((tenant, "Runbook Ltd"), (other, "Other Ltd")):
        conn.execute(
            "INSERT INTO tenant (id, name, country_code, display_currency) "
            "VALUES (%s, %s, 'NG', 'NGN')",
            (t, name),
        )
    conn.execute(CONNECTION, (connection, tenant, "111122223333", "8 hours"))
    conn.execute(CONNECTION, (str(uuid.uuid4()), other, "444455556666", "1 hour"))

    # RB-27: a manual NGN rate 7 days old (entered twice: the newer entry wins), one dated
    # after today (not in force), and a feed rate (never counted).
    today = stale.lagos_today(datetime.now(UTC))
    old = today - timedelta(days=7)
    staff = uuid.uuid4()
    conn.execute(
        "INSERT INTO app_user (id, email, auth_subject) VALUES (%s, %s, %s)",
        (staff, f"staff-{staff.hex[:8]}@example.test", f"dev|{staff.hex}"),
    )
    rate = (
        "INSERT INTO fx_rate (id, currency, rate_date, basis, rate, source, entered_by, "
        "created_at) VALUES (%s, %s, %s, 'official', %s, %s, %s, now() - %s::interval)"
    )
    conn.execute(rate, (uuid.uuid4(), "NGN", old, 1500, "manual", staff, "2 hours"))
    conn.execute(rate, (uuid.uuid4(), "NGN", old, 1510, "manual", staff, "1 hour"))
    conn.execute(rate, (uuid.uuid4(), "NGN", today + timedelta(days=3), 1600, "manual", staff, "0"))
    conn.execute(rate, (uuid.uuid4(), "KES", today, 129, "feed", None, "0"))
    conn.execute(
        "INSERT INTO audit_log (tenant_id, actor_type, action, target_type, target_id, after, "
        "row_hash) VALUES (NULL, 'system', 'fx_rate.stale_alert', 'fx_rate', %s, %s, '\\x01')",
        (
            today.isoformat(),
            json.dumps({"rates": [{"currency": "NGN"}], "recipients": 2, "sent": 1}),
        ),
    )
    _job(conn, "fx:fx.stale_alert", {"timestamp": 0}, "succeeded")

    # RB-28: one service and Region fetched 40 days ago (stale), one an hour ago; and one with
    # two versions, where the older one AWS published was fetched last: the newer one is
    # current (price_source.CURRENT_RATES), and stale. Spot; two weekly checks, the newer with
    # one option that couldn't be priced; the planner's asks.
    price = (
        "INSERT INTO aws_price_rate (service, region, sku, term, unit, usd, version, "
        "publication_date, effective_date, fetched_at) VALUES (%s, 'eu-west-2', 'SKU1', "
        "'OnDemand', 'Hrs', 0.1, %s, now() - %s::interval, now() - %s::interval, "
        "now() - %s::interval)"
    )
    conn.execute(price, ("AmazonEC2", "20261101000000", "60 days", "60 days", "40 days"))
    conn.execute(price, ("AWSLambda", "20261225000000", "6 days", "6 days", "1 hour"))
    conn.execute(price, ("AmazonS3", "20261101000000", "60 days", "60 days", "1 hour"))
    conn.execute(price, ("AmazonS3", "20261201000000", "30 days", "30 days", "50 days"))
    conn.execute(
        "INSERT INTO aws_spot_fetch (region, fetched_at) "
        "VALUES ('eu-west-2', now() - '2 days'::interval)"
    )
    check = "INSERT INTO catalogue_price_check (run_at, option_id, region, ok, reason) VALUES "
    conn.execute(check + "(now() - '7 days'::interval, 'old-option', 'eu-west-2', false, 'old')")
    # One run writes all its rows at one time, as the job does.
    conn.execute(
        check + "(now() - '1 hour'::interval, 'ecs-fargate', 'eu-west-2', true, ''), "
        "(now() - '1 hour'::interval, 'lambda', 'eu-west-2', false, 'AWSLambda: refresh_failed')"
    )
    attempt = (
        "INSERT INTO aws_price_attempt (service, region, filters_key, attempted_at, outcome) "
        "VALUES (%s, 'eu-west-2', %s, now() - '1 hour'::interval, %s)"
    )
    conn.execute(attempt, ("AmazonEC2", "k1", "ThrottlingException"))
    conn.execute(attempt, ("AmazonEC2", "k2", "ok"))
    _job(conn, "costmap:catalogue.verify_prices", {"timestamp": 0}, "failed")

    # RB-29: the workspace's email log, and the other workspace's (never shown with it).
    note = (
        "INSERT INTO notification (id, tenant_id, kind, dedupe_key, recipients, subject, status, "
        "error) VALUES (%s, %s, %s, %s, '{}', 'Subject', %s, %s)"
    )
    conn.execute(note, (uuid.uuid4(), tenant, "digest", "d1", "failed", "postmark_422: 406: no"))
    conn.execute(note, (uuid.uuid4(), tenant, "budget_alert", "b1", "sent", None))
    conn.execute(note, (uuid.uuid4(), other, "digest", "d2", "failed", "postmark_401: 10: no"))

    # RB-32: an analysis run queued today.
    _job(conn, "analysis:analysis.run", {"tenant_id": tenant}, "succeeded")

    # RB-33: the day's metrics at the budget, the month's read limit reached, two runs.
    conn.execute(
        "INSERT INTO aws_api_usage (tenant_id, day, api, units) "
        "VALUES (%s, (now() AT TIME ZONE 'UTC')::date, 'cloudwatch.GetMetricData', 20000)",
        (tenant,),
    )
    conn.execute(
        "INSERT INTO map_cw_budget (tenant_id, connection_id, month, cap_metrics, used_metrics, "
        "paused_at) VALUES (%s, %s, date_trunc('month', now() AT TIME ZONE 'UTC')::date, 1000, "
        "1000, now())",
        (tenant, connection),
    )
    run = (
        "INSERT INTO sync_run (id, tenant_id, connection_id, job_type, scope, status, "
        "started_at, est_customer_api_cost_usd) VALUES (%s, %s, %s, %s, %s, 'succeeded', now(), %s)"
    )
    conn.execute(
        run, (uuid.uuid4(), tenant, connection, "metrics.pull", '{"over_budget": 3}', None)
    )
    conn.execute(run, (uuid.uuid4(), tenant, connection, "explorer.snapshot", "{}", 0.02))

    # RB-34: the 6-hourly checks failing in both workspaces.
    for t in (tenant, other):
        _job(conn, "connectors:connection.check", {"tenant_id": t, "connection_id": "c"}, "failed")
    # RB-34: the alert's sweeps (the last one 10 minutes ago, with no answer), its incidents (one
    # open that found no staff address, one ended yesterday, one ended 40 days ago) and, RB-29,
    # its staff emails (one left sending, one refused; one sent, one still being sent: not listed).
    sweep = (
        "INSERT INTO ourside_sweep (id, finished_at, probe, status) "
        "VALUES (%s, now() - %s::interval, %s, %s)"
    )
    conn.execute(sweep, (uuid.uuid4(), "2 days", "ok", "quiet"))
    conn.execute(sweep, (uuid.uuid4(), "10 minutes", "no_answer", "no_recipient"))
    incident = (
        "INSERT INTO ourside_incident (id, started_at, opened_at, ended_at, kind, hop, code, "
        "workspaces, no_recipient) VALUES (%s, now() - %s::interval, now() - %s::interval, "
        "now() - %s::interval, %s, %s, %s, %s, %s)"
    )
    conn.execute(
        incident,
        (
            uuid.uuid4(),
            "41 days",
            "41 days",
            "40 days",
            "broker_credentials",
            "get_caller_identity",
            "ExpiredToken",
            2,
            False,
        ),
    )
    conn.execute(
        incident,
        (
            uuid.uuid4(),
            "2 days",
            "2 days",
            "1 day",
            "roles_anywhere",
            "create_session",
            "HTTP 403",
            1,
            False,
        ),
    )
    conn.execute(
        incident.replace("now() - %s::interval, %s, %s, %s, %s, %s)", "NULL, %s, %s, %s, %s, %s)"),
        (
            uuid.uuid4(),
            "1 hour",
            "15 minutes",
            "no_answer",
            "get_caller_identity",
            "EndpointConnectionError",
            0,
            True,
        ),
    )
    line = (
        "INSERT INTO staff_notification (id, dedupe_key, recipient, subject, status, error, "
        "created_at) VALUES (%s, %s, %s, 'Our own AWS access is failing (RB-34)', %s, %s, "
        "now() - %s::interval)"
    )
    conn.execute(
        line, (uuid.uuid4(), "ourside:a:failing", "a@example.test", "sending", None, "20 minutes")
    )
    conn.execute(
        line,
        (
            uuid.uuid4(),
            "ourside:a:failing",
            "b@example.test",
            "failed",
            "postmark_429: 429: no",
            "2 hours",
        ),
    )
    conn.execute(
        line, (uuid.uuid4(), "ourside:a:failing", "c@example.test", "sent", None, "2 hours")
    )
    conn.execute(
        line, (uuid.uuid4(), "ourside:b:failing", "a@example.test", "sending", None, "5 minutes")
    )
    return old


@pytest.fixture(scope="module")
def seeded() -> Iterator[Seeded]:
    try:
        admin = psycopg.connect(ADMIN_URL, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as exc:
        if os.environ.get("CLOUDOPTICS_REQUIRE_DB") == "1":
            raise
        pytest.skip(f"PostgreSQL not available: {exc}")
    name = f"cloudoptics_rb_{secrets.token_hex(4)}"
    owner = f"rb_owner_{secrets.token_hex(4)}"
    password = secrets.token_hex(12)
    admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    admin.execute(
        sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD {}").format(
            sql.Identifier(owner), sql.Literal(password)
        )
    )
    try:
        cfg = Config(str(API_DIR / "alembic.ini"))
        url = _with_db(ADMIN_URL, name)
        cfg.set_main_option("sqlalchemy.url", url.replace("postgresql://", "postgresql+psycopg://"))
        command.upgrade(cfg, "head")
        admin.execute(
            sql.SQL("ALTER ROLE cloudoptics_app LOGIN PASSWORD {}").format(
                sql.Literal(APP_PASSWORD)
            )
        )
        tenant, other, connection = (str(uuid.uuid4()) for _ in range(3))
        with psycopg.connect(url, autocommit=True) as conn:
            rate_date = _seed(conn, tenant, other, connection)
            conn.execute("SELECT set_config('mig_test.owner', %s, false)", (owner,))
            conn.execute(OWN_ALL)
            conn.execute(sql.SQL(AUDIT_PLATFORM_OWNER).format(sql.Identifier(owner)))
        host = url.split("@", 1)[1]
        yield Seeded(
            name=name,
            owner=f"postgresql://{owner}:{password}@{host}",
            app=f"postgresql://cloudoptics_app:{APP_PASSWORD}@{host}",
            owner_role=owner,
            tenant=tenant,
            other=other,
            connection=connection,
            lagos_today=stale.lagos_today(datetime.now(UTC)),
            rate_date=rate_date,
        )
    finally:
        admin.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )
        admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(owner)))
        admin.close()


def filled(db: Seeded, block: str) -> str:
    out = block.replace("<tenant-id>", db.tenant)
    assert not re.search(r"<[a-z][a-z-]*>", out), out
    return out


Result = tuple[list[str], list[tuple[Any, ...]]]


def run_all(db: Seeded, role: str, block: str) -> list[Result]:
    """The block as written (placeholders filled), statement by statement on one connection, in
    one read-only transaction, as ``role``. Each statement's columns and rows."""
    out: list[Result] = []
    with psycopg.connect(db.owner if role == "owner" else db.app) as conn:
        conn.read_only = True
        cur = conn.cursor()
        for statement in statements(filled(db, block)):
            cur.execute(statement)  # a runbook's own SQL, as written
            assert cur.description is not None
            out.append(([c.name for c in cur.description], cur.fetchall()))
        conn.rollback()
    return out


def run_block(db: Seeded, role: str, block: str) -> Result:
    """The last statement's columns and rows (``run_all``)."""
    return run_all(db, role, block)[-1]


def _as_owner_reads(db: Seeded) -> list[tuple[Any, ...]]:
    """Proof that the owner is no superuser here: the workspace's email log, read without a
    workspace, shows nothing (FORCE row-level security binds the owner)."""
    with psycopg.connect(db.owner) as conn:
        flags = conn.execute(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
        ).fetchall()
        assert flags == [(False, False)]
        return conn.execute("SELECT count(*) FROM notification").fetchall()


# --- the SQL blocks ----------------------------------------------------------------------------

Check = Callable[[Seeded, list[tuple[Any, ...]]], None]


def _f1(db: Seeded, rows: list[tuple[Any, ...]]) -> None:
    # The newest entry of the newest date on or before today; the future rate and the feed's
    # are not listed; the age is the staff page's own count.
    days = stale.working_days_since(db.rate_date, db.lagos_today)
    assert [(c.strip(), b, int(r), d, n) for c, b, r, d, n in rows] == [
        ("NGN", "official", 1510, db.rate_date, days)
    ]
    assert stale.is_stale(days)


def _f2(db: Seeded, rows: list[tuple[Any, ...]]) -> None:
    assert [(r[1], r[2]) for r in rows] == [("succeeded", 1)]


def _f3(db: Seeded, rows: list[tuple[Any, ...]]) -> None:
    assert [(r[0], r[2], r[3], r[4]) for r in rows] == [(db.lagos_today.isoformat(), 1, 1, 2)]


def _p1(db: Seeded, rows: list[tuple[Any, ...]]) -> None:
    # S3's current version is the newer one AWS published, last fetched 50 days ago: stale,
    # although its older version was fetched an hour ago (review #259 S1).
    assert [(r[0], r[1], r[2], r[5]) for r in rows] == [
        ("AmazonS3", "eu-west-2", "20261201000000", True),
        ("AmazonEC2", "eu-west-2", "20261101000000", True),
        ("AWSLambda", "eu-west-2", "20261225000000", False),
    ]


def _p2(db: Seeded, rows: list[tuple[Any, ...]]) -> None:
    assert [(r[0], r[2]) for r in rows] == [("eu-west-2", False)]


def _p3(db: Seeded, rows: list[tuple[Any, ...]]) -> None:
    assert [(r[1], r[2], r[3]) for r in rows] == [
        ("eu-west-2", "lambda", "AWSLambda: refresh_failed")
    ]


def _p4(db: Seeded, rows: list[tuple[Any, ...]]) -> None:
    assert [r[:4] for r in rows] == [("AmazonEC2", "eu-west-2", "ThrottlingException", 1)]


def _p5(db: Seeded, rows: list[tuple[Any, ...]]) -> None:
    assert [(r[1], r[2]) for r in rows] == [("costmap:catalogue.verify_prices", 1)]


def _e1(db: Seeded, rows: list[tuple[Any, ...]]) -> None:
    # Only this workspace's line that did not go; the other workspace's stays hidden.
    assert [r[:4] for r in rows] == [("digest", "failed", "postmark_422", 1)]


def _k1(db: Seeded, rows: list[tuple[Any, ...]]) -> None:
    assert sorted(str(r[0]) for r in rows) == sorted([db.tenant, db.other])


def _k2(db: Seeded, rows: list[tuple[Any, ...]]) -> None:
    # K3's test may have queued one more by now.
    assert ("succeeded", 1) in [r[:2] for r in rows]


def _b1(db: Seeded, rows: list[tuple[Any, ...]]) -> None:
    assert [r[1:] for r in rows] == [("cloudwatch.GetMetricData", 20000)]


def _b2(db: Seeded, rows: list[tuple[Any, ...]]) -> None:
    assert [(str(r[0]), r[2], r[3]) for r in rows] == [(db.connection, 1000, 1000)]
    assert rows[0][6] is not None  # paused


def _b3(db: Seeded, rows: list[tuple[Any, ...]]) -> None:
    got = {r[0]: (r[1], None if r[2] is None else float(r[2]), r[3]) for r in rows}
    assert got == {"explorer.snapshot": (1, 0.02, 0), "metrics.pull": (1, None, 1)}


def _a1(db: Seeded, rows: list[tuple[Any, ...]]) -> None:
    assert [r[:3] for r in rows] == [("healthy", 2, 1)]


def _a2(db: Seeded, rows: list[tuple[Any, ...]]) -> None:
    assert [r[:3] for r in rows] == [("connectors:connection.check", 2, 2)]


def _a4(db: Seeded, rows: list[tuple[Any, ...]]) -> None:
    # The last sweep, 10 minutes ago, got no answer; one in the last 24 hours; it is running.
    assert [r[1:] for r in rows] == [("no_answer", 1, True)]
    assert rows[0][0] is not None


def _a5(db: Seeded, rows: list[tuple[Any, ...]]) -> None:
    # The open one first, nobody emailed; the one ended 40 days ago is not listed.
    assert [(r[0], r[1], r[3] is None, r[4], r[5]) for r in rows] == [
        ("no_answer", "EndpointConnectionError", True, 0, True),
        ("roles_anywhere", "HTTP 403", False, 1, False),
    ]


def _e3(db: Seeded, rows: list[tuple[Any, ...]]) -> None:
    # The line sending for 20 minutes and the refused one; not the sent one, nor the one that
    # began 5 minutes ago.
    assert [(r[0], r[1], r[3], r[4]) for r in rows] == [
        ("sending", "ourside:a:failing", None, 1),
        ("failed", "ourside:a:failing", "postmark_429", 1),
    ]


#: Each block's columns, in order, and what its rows must be on the seeded data.
EXPECTED: dict[str, tuple[list[str], Check]] = {
    "F1": (["currency", "basis", "rate", "rate_date", "working_days"], _f1),
    "F2": (["id", "status", "attempts", "queued_at", "last_event"], _f2),
    "F3": (["lagos_date", "occurred_at", "stale_rates", "sent", "owners"], _f3),
    "P1": (
        ["service", "region", "version", "publication_date", "last_fetched", "stale"],
        _p1,
    ),
    "P2": (["region", "fetched_at", "stale"], _p2),
    "P3": (["run_at", "region", "option_id", "reason"], _p3),
    "P4": (["service", "region", "outcome", "prices", "latest"], _p4),
    "P5": (["id", "task_name", "attempts", "failed_at"], _p5),
    "E1": (["kind", "status", "error_kind", "emails", "latest"], _e1),
    "E3": (["status", "dedupe_key", "subject", "error_kind", "emails", "latest"], _e3),
    "K1": (["tenant_id"], _k1),
    "K2": (["status", "runs", "latest"], _k2),
    "B1": (["day", "api", "units"], _b1),
    "B2": (
        [
            "connection_id",
            "month",
            "cap_metrics",
            "used_metrics",
            "spent_usd",
            "unpriced_metrics",
            "paused_at",
        ],
        _b2,
    ),
    "B3": (["job_type", "runs", "est_cost_usd", "held_for_budget"], _b3),
    "A1": (["status", "connections", "not_checked_7h", "oldest_check"], _a1),
    "A2": (["task_name", "failed_jobs", "workspaces", "latest"], _a2),
    "A4": (["last_sweep", "last_probe", "sweeps_24h", "ran_30m"], _a4),
    "A5": (["kind", "code", "started_at", "ended_at", "workspaces", "no_recipient"], _a5),
}


def test_every_runbook_rb07_listed_is_written_and_ticked() -> None:
    text = RUNBOOKS.read_text(encoding="utf-8")
    listed = text.split("### RB-07", 1)[1].split("\n---", 1)[0]
    assert "Still to write" not in listed
    items = [line for line in listed.splitlines() if line.startswith("- ")]
    assert len(items) == 8
    assert all(line.startswith("- [x] ") for line in items)
    assert sorted(re.findall(r"RB-\d+", "\n".join(items))) == NEW
    for rb in NEW:
        assert f"\n### {rb}: " in text
    assert "not applicable until built" in runbook("RB-30").lower()


def test_every_sql_block_is_labelled_with_its_role_and_expected() -> None:
    assert set(sql_blocks()) == set(EXPECTED)


@pytest.mark.parametrize("label", sorted(EXPECTED))
def test_each_runbook_query_runs_as_written_as_its_role(seeded: Seeded, label: str) -> None:
    role, block = sql_blocks()[label]
    names, rows = run_block(seeded, role, block)
    columns, check = EXPECTED[label]
    assert names == columns
    check(seeded, rows)


def test_the_owner_here_is_bound_by_row_security(seeded: Seeded) -> None:
    assert _as_owner_reads(seeded) == [(0,)]
    # F3 reads platform rows only through the owner's own policy, which the app role lacks.
    _, block = sql_blocks()["F3"]
    assert run_block(seeded, "app role", block)[1] == []


APP_ROLE_BLOCKS = sorted(label for label, (role, _) in sql_blocks().items() if role == "app role")


def printed(results: list[Result]) -> list[str]:
    """What the operator must see for these results: each one's column names, then its rows."""
    lines: list[str] = []
    for names, rows in results:
        lines.append(" | ".join(names))
        lines.extend(str(row) for row in rows)
    return lines


@pytest.mark.parametrize("label", APP_ROLE_BLOCKS)
def test_each_app_role_block_prints_its_rows_through_the_console_template(
    seeded: Seeded, label: str
) -> None:
    """The block goes into §4.1's code where the doc says, and that code runs as written, as one
    ``execute`` in the worker console's way (``python -``, the app role's URL): every result,
    the ``set_config`` one included, is printed, and the last is the block's answer."""
    _, block = sql_blocks()[label]
    assert '"""' not in block and "\\" not in block  # pasted between the quotes as it is
    slot = f'\nQUERY = """\n{filled(seeded, block)}"""\n'
    out = console(seeded, console_template().replace(TEMPLATE_SLOT, slot)).splitlines()
    results = run_all(seeded, "app role", block)
    assert out == printed(results)
    names, rows = results[-1]
    columns, check = EXPECTED[label]
    assert names == columns
    check(seeded, rows)


def _order_by(sql_text: str) -> str:
    """The order that picks each (service, Region)'s current version: the keys after the
    service and the Region (``CURRENT_RATES`` walks its index Region first, in both steps)."""
    found = set(
        re.findall(
            r"ORDER BY (?:service, region|region, service), (\w+ DESC(?:, \w+ DESC)*)", sql_text
        )
    )
    assert len(found) == 1, sql_text
    return " ".join(found.pop().split())


def test_p1_reads_the_version_the_reports_read(seeded: Seeded) -> None:
    from cloudoptics.costmap import price_source

    current = str(price_source.CURRENT_RATES)
    _, block = sql_blocks()["P1"]
    assert _order_by(block) == _order_by(current)
    with psycopg.connect(seeded.app) as conn:
        conn.read_only = True
        cards = conn.execute(
            current.replace(":regions", "%(regions)s"), {"regions": ["eu-west-2"]}
        ).fetchall()
    _, rows = run_block(seeded, "app role", block)
    assert {(r[0], r[1]): r[2] for r in rows} == {(r[0], r[1]): r[7] for r in cards}


# --- the console snippets ----------------------------------------------------------------------

#: The worker console runs Linux. On Windows (local runs only), psycopg's async connections need
#: the selector event loop: set before the snippet, which itself runs unchanged.
PRELUDE = (
    "import asyncio, sys\n"
    "if sys.platform == 'win32':\n"
    "    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())\n"
    "exec(compile(sys.stdin.read(), 'snippet', 'exec'))\n"
)


def console(db: Seeded, code: str, **env: str) -> str:
    """Run a snippet as the worker console would: ``python -`` with the app's settings."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith("CLOUDOPTICS_")}
    plus = "postgresql+psycopg://"
    clean |= {
        "CLOUDOPTICS_ENVIRONMENT": "test",
        "CLOUDOPTICS_AUTH_MODE": "dev",
        "CLOUDOPTICS_JOBS_MODE": "queue",
        "CLOUDOPTICS_DATABASE_URL": db.owner.replace("postgresql://", plus),
        "CLOUDOPTICS_APP_DATABASE_URL": db.app.replace("postgresql://", plus),
        **env,
    }
    done = subprocess.run(  # noqa: S603 - this interpreter, the runbook's own code
        [sys.executable, "-c", PRELUDE],
        input=code,
        capture_output=True,
        text=True,
        env=clean,
        cwd=API_DIR,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    return done.stdout


def _queued(db: Seeded, task: str) -> list[tuple[Any, ...]]:
    with psycopg.connect(db.app) as conn:
        return conn.execute(
            "SELECT args, lock, queueing_lock FROM procrastinate_jobs "
            "WHERE task_name = %s AND status = 'todo'",
            (task,),
        ).fetchall()


def test_snippets_are_labelled() -> None:
    assert set(snippets()) == {"P6", "E2", "K3", "A3"}


def test_p6_queues_a_price_job_once(seeded: Seeded) -> None:
    code = snippets()["P6"]
    assert console(seeded, code).strip() == "queued"
    assert console(seeded, code).strip() == "one is already waiting"
    [(args, lock, queueing_lock)] = _queued(seeded, "costmap:catalogue.verify_prices")
    assert (lock, queueing_lock) == ("catalogue.verify_prices", "catalogue.verify_prices")
    assert isinstance(args["timestamp"], int)


def test_k3_queues_the_engine_for_the_listed_workspaces(seeded: Seeded) -> None:
    code = snippets()["K3"]
    assert code.count("<tenant-id>") == 1
    code = code.replace("<tenant-id>", seeded.tenant)
    assert console(seeded, code).startswith("1 workspaces asked for")
    console(seeded, code)  # again: folded into the one waiting
    [(args, lock, queueing_lock)] = _queued(seeded, "analysis:analysis.run")
    assert args == {"tenant_id": seeded.tenant}
    assert (lock, queueing_lock) == (
        f"recommendations:{seeded.tenant}",
        f"analysis:{seeded.tenant}",
    )


def test_e2_prints_postmarks_status_and_never_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    code = snippets()["E2"]
    token = f"tok-{secrets.token_hex(8)}"
    seen: list[httpx.Request] = []

    def fake_get(url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
        request = httpx.Request("GET", url, headers=headers)
        seen.append(request)
        return httpx.Response(401, json={"ErrorCode": 10, "Message": "no"}, request=request)

    monkeypatch.setattr(httpx, "get", fake_get)
    for value, expected in ((token, "Postmark answered HTTP 401"), ("", "no Postmark token")):
        monkeypatch.setenv("CLOUDOPTICS_POSTMARK_SERVER_TOKEN", value)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            exec(compile(code, "E2", "exec"), {"__name__": "__main__"})  # noqa: S102
        assert out.getvalue().startswith(expected)
        assert token not in out.getvalue()
    [request] = seen
    assert str(request.url) == "https://api.postmarkapp.com/server"
    assert request.headers["X-Postmark-Server-Token"] == token


def test_a3_names_the_credentials_and_the_certificate_date_only(seeded: Seeded) -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "runbook-test")])
    expires = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime(2026, 1, 1, tzinfo=UTC))
        .not_valid_after(expires)
        .sign(key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM).decode()
    code = snippets()["A3"]
    secret = f"not-printed-{secrets.token_hex(6)}"
    out = console(
        seeded,
        code,
        CLOUDOPTICS_ROLES_ANYWHERE_CERTIFICATE=pem,
        CLOUDOPTICS_ROLES_ANYWHERE_PRIVATE_KEY=secret,
    )
    assert out.strip() == f"roles-anywhere; certificate expires {expires.isoformat()}"
    assert console(seeded, code, AWS_SECRET_ACCESS_KEY=secret).strip() == "iam-user (access key)"


# --- every name the runbooks use exists --------------------------------------------------------


def test_every_setting_named_is_one_the_app_reads() -> None:
    names = set(re.findall(r"CLOUDOPTICS_([A-Z0-9_]+)", section()))
    assert names, "the runbooks name settings"
    assert {n.lower() for n in names} <= set(Settings.model_fields)


def _provision() -> Any:
    import importlib.util

    path = ROOT / "infra" / "digitalocean" / "provision.py"
    spec = importlib.util.spec_from_file_location("provision_for_runbooks", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


#: Upper-case names that are not GitHub names: code constants (module -> names) and the
#: snippets' own variables.
CONSTANTS = {
    "costmap/options/rates.py": {"STALE_AFTER_DAYS"},
    "costmap/price_source.py": {"CURRENT_RATES", "LISTED_ASKED_DAYS", "MAX_WIDEN_REFS"},
    "connectors/validation.py": {"CE_CALL_COST_USD"},
    "costmap/graph.py": {"GRAPH_VERSION"},
    "costmap/costs.py": {"COST_VERSION"},
    "recommendations/verification.py": {"CHECKS"},
    "analysis/registry.py": {"ENGINE_VERSION"},
}
SNIPPET_NAMES = {"TASK", "LOCK", "TENANTS"}


def test_every_github_name_and_constant_named_exists() -> None:
    provision = _provision()
    carried = set(provision.RUNTIME_PLAIN.values()) | set(provision.RUNTIME_SECRET.values())
    named = set(re.findall(r"`([A-Z][A-Z0-9_]+)`", section())) - {
        n for n in re.findall(r"`([A-Z][A-Z0-9_]+)`", section()) if n.startswith("CLOUDOPTICS_")
    }
    constants = {n for names in CONSTANTS.values() for n in names}
    for n in sorted(named):
        if n == "REGION":
            assert provision.REGION == "lon1"
        elif n in constants:
            module = next(m for m, names in CONSTANTS.items() if n in names)
            source = (SRC / module).read_text(encoding="utf-8")
            assert re.search(rf"^{n}\b[^=\n]*= ", source, re.M), n
        else:
            assert n in carried | SNIPPET_NAMES, f"{n} is not a GitHub name Staging setup carries"
    assert set(provision.RUNTIME_SWITCHES.values()) >= {
        "FX_STALE_ALERTS",
        "COSTMAP_MOVES",
        "DATA_LOCATION",
        "NARRATIVE_ENABLED",
        "MAPPING_RELOAD_ENABLED",
        "WEEKLY_REVIEW",
    }


#: Lists the job names as the worker registers them: a fresh interpreter builds the job app
#: once. In this process an earlier test may have cleared ``get_job_app``'s cache, and
#: procrastinate prefixes each blueprint's namespace again on every build
#: (``Blueprint.add_tasks_from``), so names read here could be doubled (review #259 N7).
LIST_TASKS = (
    "from cloudoptics.platform.jobs import get_job_app\n"
    "print('\\n'.join(sorted(get_job_app().tasks)))\n"
)


def test_every_task_named_is_registered(seeded: Seeded) -> None:
    named = set(re.findall(r"\b([a-z_]+:[a-z_]+\.[a-z_.]+)\b", section()))
    assert "fx:fx.stale_alert" in named
    registered = set(console(seeded, LIST_TASKS).split())
    assert "fx:fx.stale_alert" in registered
    assert named <= registered


def _strings(path: Path) -> set[str]:
    """Every string literal of a module, an f-string with ``{}`` for each value."""
    out: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            out.add(node.value)
        elif isinstance(node, ast.JoinedStr):
            out.add("".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values))
    return out


#: Each message the runbooks quote: as the runbook writes it, the module, and as the code does.
MESSAGES = [
    (
        "`fx stale-rate alert for <date>: no rate owner or staff address to email`",
        "fx/stale.py",
        "fx stale-rate alert for %s: no rate owner or staff address to email",
    ),
    (
        "`fx stale-rate alert for <date>: N of M emails sent`",
        "fx/stale.py",
        "fx stale-rate alert for %s: %d of %d emails sent",
    ),
    (
        "`fx stale-rate alert for <date>: out of time after N of M emails`",
        "fx/stale.py",
        "fx stale-rate alert for %s: out of time after %d of %d emails",
    ),
    ("(`sent to nobody`)", "fx/stale.py", "fx stale-rate alert for {} sent to nobody"),
    (
        '"Exchange rates more than 3 working days old"',
        "fx/stale.py",
        "Exchange rates more than 3 working days old",
    ),
    ("(Postmark tag `fx-stale-rates`)", "fx/stale.py", "fx-stale-rates"),
    (
        "`fx stale-rate email <Lagos date> not sent: <error type>`",
        "notifications/email.py",
        "%s email %s not sent: %s",
    ),
    (
        "Check it and resend with confirm set to true.",
        "fx/service.py",
        "The new rate differs from the {} rate ({}) by {}. Check it and resend with confirm set "
        "to true.",
    ),
    (
        '"Cost map: N deployment options couldn\'t be priced"',
        "costmap/deploy_jobs.py",
        "Cost map: {} deployment options couldn't be priced",
    ),
    (
        '"Cost map: N deployment options need their sources re-checked"',
        "costmap/deploy_jobs.py",
        "Cost map: {} deployment options need their sources re-checked",
    ),
    ("(tag `costmap-catalogue`)", "costmap/deploy_jobs.py", "costmap-catalogue"),
    (
        "`costmap.catalogue.verify_prices.fetch_failed error=<type>`",
        "costmap/deploy_jobs.py",
        "costmap.catalogue.verify_prices.fetch_failed",
    ),
    (
        "`costmap.missing_refs.fetch_failed refs=N error=<type>`",
        "costmap/deploy_jobs.py",
        "costmap.missing_refs.fetch_failed",
    ),
    ("`costmap.catalogue.no_admins`", "costmap/deploy_jobs.py", "costmap.catalogue.no_admins"),
    (
        "`costmap.arch_prices.fetch_failed`",
        "costmap/arch_jobs.py",
        "costmap.arch_prices.fetch_failed",
    ),
    (
        "`location.prices.fetch_failed refs=N error=<type>`",
        "location/jobs.py",
        "location.prices.fetch_failed",
    ),
    ("`costmap.prices.page_cap`", "costmap/price_source.py", "costmap.prices.page_cap"),
    (
        "`costmap.spot.region_failed region=… error=<AWS code>`",
        "costmap/price_source.py",
        "costmap.spot.region_failed",
    ),
    (
        '"prices are out of date; we\'ll try again"',
        "costmap/options/rates.py",
        "prices are out of date; we'll try again",
    ),
    ('"couldn\'t price: price not cached yet"', "costmap/report/copy.py", "price not cached yet"),
    # RB-29 after EMAIL-ONCE (#258): one line for every email sent with deliver or attempt.
    (
        "`<what> email <ref> not sent: <type>`",
        "notifications/email.py",
        "%s email %s not sent: %s",
    ),
    ("as in `EmailError (ErrorCode 406)`", "notifications/email.py", "{} (ErrorCode {})"),
    ("`deletion email not sent: <type>`", "privacy/service.py", "deletion email not sent: %s"),
    (
        "`costmap build request <id> email not sent (<type>)`",
        "costmap/jobs.py",
        "costmap build request %s email not sent (%s)",
    ),
    (
        "`<what> email <ref>: no clear answer (<type>), so it may have been sent; it is not sent "
        "again`",
        "notifications/email.py",
        "%s email %s: no clear answer (%s), so it may have been sent; it is not sent again",
    ),
    (
        "`fx stale-rate email <Lagos date>: no clear answer (<error type>), so it may have been "
        "sent; it is not sent again`",
        "notifications/email.py",
        "%s email %s: no clear answer (%s), so it may have been sent; it is not sent again",
    ),
    (
        "`cost map catalogue email costmap-catalogue not sent: <error type>`",
        "notifications/email.py",
        "%s email %s not sent: %s",
    ),
    (
        "`cost map catalogue email costmap-catalogue not sent",
        "costmap/deploy_jobs.py",
        "cost map catalogue",
    ),
    (
        "\"We can't confirm delivery to N recipient(s); they may have it, so it won't be sent to "
        'them again."',
        "apps/web/src/pages/Reports.tsx",
        "We can't confirm delivery to ${send.data.heldBack} recipient${send.data.heldBack === 1 "
        "? '' : 's'}; they may have it, so it won't be sent to them again.",
    ),
    ("(`postmark_<status>: <ErrorCode>: …`)", "notifications/email.py", "postmark_{}: {}"),
    ("`postmark_unreachable: <type>`", "notifications/email.py", "postmark_unreachable: {}"),
    (
        "`connection <id> of tenant <id> not checked: AWS gave no answer at <check> (<code>)`",
        "connectors/service.py",
        "connection %s of tenant %s not checked: AWS gave no answer at %s (%s)",
    ),
    (
        "`broker credentials not renewed, the current ones are used until they expire: <code>`",
        "connectors/aws.py",
        "broker credentials not renewed, the current ones are used until they expire: %s",
    ),
    (
        '"the Roles Anywhere certificate has expired: run Staging setup or Production setup …"',
        "connectors/rolesanywhere.py",
        "the Roles Anywhere certificate has expired: run Staging setup or Production setup "
        "(whichever environment this is) to rotate it",
    ),
    (
        '"CreateSession failed: HTTP 403 …"',
        "connectors/rolesanywhere.py",
        "CreateSession failed: HTTP {} {}",
    ),
    ('"CreateSession failed: <type>"', "connectors/rolesanywhere.py", "CreateSession failed: {}"),
    (
        '"CreateSession answered without credentials"',
        "connectors/rolesanywhere.py",
        "CreateSession answered without credentials",
    ),
    (
        "`roles_anywhere.certificate_expiring expires=<time>`",
        "connectors/rolesanywhere.py",
        "roles_anywhere.certificate_expiring",
    ),
    (
        '"Paused: this month\'s CloudWatch read limit is reached"',
        "apps/web/src/pages/applications/words.ts",
        "Paused: this month's CloudWatch read limit is reached",
    ),
    ('("Raise the limit",', "apps/web/src/pages/applications/words.ts", "'Raise the limit'"),
    # RB-28: the Price List version switch (#239) and the region planner.
    (
        "`costmap.prices.widen service=… region=… refs=N`",
        "costmap/price_source.py",
        "costmap.prices.widen",
    ),
    (
        "`costmap.prices.widen_deferred service=… region=… refs=N`",
        "costmap/price_source.py",
        "costmap.prices.widen_deferred",
    ),
    (
        "`costmap.prices.switch_refused service=… region=…`",
        "costmap/price_source.py",
        "costmap.prices.switch_refused",
    ),
    (
        "`costmap.prices.widen_unfetched service=… region=… error=<type>`",
        "costmap/price_source.py",
        "costmap.prices.widen_unfetched",
    ),
    (
        "`costmap.prices.listed_unreadable service=… region=…`",
        "costmap/price_source.py",
        "costmap.prices.listed_unreadable",
    ),
    (
        "`costmap.prices.stale_version service=… region=…`",
        "costmap/price_source.py",
        "costmap.prices.stale_version",
    ),
    # RB-28: the account's shared GetProducts bucket (PRICE-QUOTA).
    (
        "`costmap.prices.fetch_failed service=… region=… error=<type>`",
        "costmap/price_source.py",
        "costmap.prices.fetch_failed",
    ),
    (
        "`costmap.prices.widen_failed service=… region=… error=<type>`",
        "costmap/price_source.py",
        "costmap.prices.widen_failed",
    ),
    (
        "`costmap.prices.quota_unshared error=<type>`",
        "costmap/price_source.py",
        "costmap.prices.quota_unshared",
    ),
    ("`group_busy`", "costmap/price_source.py", "group_busy"),
    ("`stale_version`", "costmap/price_source.py", "stale_version"),
    ("(`partial_version`)", "costmap/price_source.py", "partial_version"),
    ("(`mixed_versions`)", "costmap/price_source.py", "mixed_versions"),
    ("`location.prices.cancelled refs=N`", "location/jobs.py", "location.prices.cancelled"),
    (
        "`location.prices.attempt_not_recorded error=<type>`",
        "location/jobs.py",
        "location.prices.attempt_not_recorded",
    ),
    (
        "`location.prices.cooling_down refs=N`",
        "location/jobs.py",
        "location.prices.cooling_down",
    ),
    # RB-27, RB-29 and RB-33: the words on the pages and in the workflows (review #259 N8).
    ('the badge "Stale"', "apps/web/src/pages/staff/rateWords.ts", "stale: 'Stale',"),
    ('the row "Up to date"', "apps/web/src/pages/staff/rateWords.ts", "fresh: 'Up to date',"),
    ('"1 rate is stale."', "apps/web/src/pages/staff/rateWords.ts", "'1 rate is stale.'"),
    ('"N rates are stale."', "apps/web/src/pages/staff/rateWords.ts", "rates are stale.`"),
    ('("≈" before the amount)', "apps/web/src/lib/money.ts", "`≈${text}`"),
    ('"$1,234.00 (no NGN rate)"', "apps/web/src/lib/money.ts", "`${text} (no ${wanted} rate)`"),
    (
        '"Check the Postmark token works"',
        ".github/workflows/staging-setup.yml",
        "- name: Check the Postmark token works",
    ),
    (
        "`budget: N resources wait for tomorrow's budget`",
        "metrics/puller.py",
        "budget: {} resources wait for tomorrow's budget",
    ),
    # RB-34: the staff alert about our own AWS access (OURSIDE-ALERT).
    *(
        (f"`{subject}`", "connectors/ourside.py", subject)
        for subject in (
            "Our own AWS access is failing (RB-34)",
            "AWS is not answering our own calls (RB-34)",
            "Our own AWS access is working again (RB-34)",
            "Roles Anywhere certificate expires within 7 days (RB-34)",
            "Roles Anywhere certificate expires within 1 day (RB-34)",
        )
    ),
    (
        "`our own AWS access: the check of our credentials got no answer: <code>`",
        "connectors/ourside.py",
        "our own AWS access: the check of our credentials got no answer: %s",
    ),
    (
        "`our own AWS access alert (<stage>): no staff address to email`",
        "connectors/ourside.py",
        "our own AWS access alert (%s): no staff address to email",
    ),
    (
        "`our own AWS access refused: <code> at get_caller_identity (broker_credentials)`",
        "connectors/ourside.py",
        "our own AWS access refused: %s at %s (%s)",
    ),
    (
        "`refusing to start in production: CLOUDOPTICS_PLATFORM_ADMIN_EMAILS is not set (the AWS "
        "access alert emails staff there, docs/11g RB-34)`",
        "platform/settings.py",
        "CLOUDOPTICS_PLATFORM_ADMIN_EMAILS is not set (the AWS access alert emails staff there, "
        "docs/11g RB-34)",
    ),
    (
        "`CLOUDOPTICS_PLATFORM_ADMIN_EMAILS is not set: the AWS access alert emails no one "
        "(docs/11g RB-34)`",
        "platform/settings.py",
        "CLOUDOPTICS_PLATFORM_ADMIN_EMAILS is not set: the AWS access alert emails no one "
        "(docs/11g RB-34)",
    ),
    # RB-34: what "Check again" says when a queued check could not run (#256).
    (
        "\"We couldn't check this connection just now. Nothing about it has changed; try again "
        'in a few minutes."',
        "apps/web/src/lib/checkAgain.ts",
        "\"We couldn't check this connection just now. Nothing about it has changed; try again "
        'in a few minutes."',
    ),
    # RB-32: a rule change expires what the changed rule no longer finds (RULE-FIX-VERIFY).
    ("the check `rule_changed`", "recommendations/verification.py", "rule_changed"),
    (
        'CI fails with "bump the rule version"',
        "apps/api/tests/rule_digests.py",
        "bump the rule version",
    ),
    # RB-32: the shared engine path has a version of its own (review of #269, round 1: S2).
    (
        'CI fails with "bump the engine version"',
        "apps/api/tests/rule_digests.py",
        "bump the engine version",
    ),
]


@pytest.mark.parametrize(("quoted", "module", "code"), MESSAGES)
def test_each_message_quoted_is_the_codes(quoted: str, module: str, code: str) -> None:
    assert quoted in section()
    if module.startswith(("apps/", ".github/")):
        assert code in (ROOT / module).read_text(encoding="utf-8")
    else:
        assert code in _strings(SRC / module)


def test_every_email_what_named_is_the_codes() -> None:
    """RB-29 names every ``what`` an email's log line can start with: exactly the ``what=``
    values the code passes to ``deliver``, ``attempt`` and ``notifications.once``."""
    named = re.search(r"and `<what>` is (?P<list>.*?)\. The two emails", runbook("RB-29"))
    assert named is not None
    written = set(re.findall(r"`([a-z -]+)`", named["list"]))
    used: set[str] = set()
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                used |= {
                    k.value.value
                    for k in node.keywords
                    if k.arg == "what"
                    and isinstance(k.value, ast.Constant)
                    and isinstance(k.value.value, str)
                }
    assert written == used


#: A structured log line as the runbooks quote it: the event, then each ``key=``.
LOG_LINE = re.compile(r"^`(?P<event>[a-z_.]+)(?P<keys>(?: [a-z_]+=(?:<[^>]*>|[^ `<]+))+)`$")
LOG_LINES = [(q, m, c) for q, m, c in MESSAGES if LOG_LINE.match(q)]


def _keys_logged(path: Path, event: str) -> list[set[str]]:
    """The keyword names of each call in ``path`` whose first argument is ``event``."""
    return [
        {k.arg or "**" for k in node.keywords}
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == event
    ]


@pytest.mark.parametrize(("quoted", "module", "code"), LOG_LINES)
def test_each_log_key_quoted_is_the_codes(quoted: str, module: str, code: str) -> None:
    """The keys a runbook says a log line carries are the ones the code logs with that event
    (review #259 R1-6): an operator searches the log for them."""
    match = LOG_LINE.match(quoted)
    assert match is not None and match["event"] == code
    keys = set(re.findall(r" ([a-z_]+)=", match["keys"]))
    calls = _keys_logged(SRC / module, code)
    assert calls, f"no call logs {code}"
    assert any(keys <= logged for logged in calls), (keys, calls)


def test_every_structured_log_line_quoted_is_key_checked() -> None:
    # 14, and PRICE-QUOTA's fetch_failed, widen_failed and quota_unshared.
    assert len(LOG_LINES) == 17


def test_procrastinates_failure_line_is_as_quoted() -> None:
    """RB-27, RB-28 and RB-34 quote the line Procrastinate logs when a job ends failed."""
    import procrastinate.worker

    source = Path(procrastinate.worker.__file__).read_text(encoding="utf-8")
    assert 'f"Job {context.job.call_string} ended with status: {log_title}, "' in source
    assert '"job_error", "Error"' in source
    assert "ended with status: Error, …`" in section()


# --- every threshold an operator acts on is the code's -----------------------------------------


def _pct(x: float) -> str:
    return f"{round(x * 100, 6):g}"


def _cron(module: Any, task: Any) -> tuple[list[str], str]:
    """A periodic task's cron fields and time zone, found by the task object in its module's
    blueprint (the task's name changes once the job app is built)."""
    found = [
        pt for pt in module.blueprint.periodic_registry.periodic_tasks.values() if pt.task is task
    ]
    assert len(found) == 1, task
    return found[0].cron.split(), str(found[0].tzinfo or "UTC")


def _when(module: Any, task: Any) -> str:
    """When a periodic task runs, in the runbooks' words: "daily 05:20 UTC", "each working day
    at 08:15 Lagos time", "every 12 hours at :47", "hourly at :41"."""
    (minute, hour, dom, month, dow), zone = _cron(module, task)
    assert (dom, month) == ("*", "*")
    if hour == "*":
        assert dow == "*"
        return f"hourly at :{int(minute):02d}"
    if hour.startswith("*/"):
        assert dow == "*"
        return f"every {hour[2:]} hours at :{int(minute):02d}"
    at = f"{int(hour):02d}:{int(minute):02d}"
    if zone == "Africa/Lagos":
        days = {"1-5": "each working day at"}[dow]
        return f"{days} {at} Lagos time"
    assert zone == "UTC"
    days = {"*": "daily", "1": "Mondays"}[dow]
    return f"{days} {at} UTC"


def _span(gap: timedelta) -> str:
    """A wait in the runbooks' words: "15 minutes", "1 hour", "4 hours"."""
    seconds = int(gap.total_seconds())
    if seconds % 3600:
        assert seconds % 60 == 0
        return f"{seconds // 60} minutes"
    hours = seconds // 3600
    return "1 hour" if hours == 1 else f"{hours} hours"


def thresholds() -> list[tuple[str, str]]:
    """(runbook, the words it states) for each number an operator acts on, built from the code's
    own value (review #259 S3; schedules, retries, waits and HTTP limits, R1-5): changing either
    side fails."""
    import procrastinate

    from cloudoptics.commitments import service as commitments
    from cloudoptics.connectors import jobs as connector_jobs
    from cloudoptics.connectors import ourside, rolesanywhere, validation
    from cloudoptics.costmap import (
        arch_jobs,
        deploy_jobs,
        deploy_routes,
        price_source,
        profile_jobs,
    )
    from cloudoptics.costmap import jobs as costmap_jobs
    from cloudoptics.costmap.deploy import workloads
    from cloudoptics.costmap.options import catalogue, rates
    from cloudoptics.fx import feed
    from cloudoptics.fx import service as fx_service
    from cloudoptics.guardrails import aws as guardrails_aws
    from cloudoptics.ingestion import explorer
    from cloudoptics.inventory import jobs as inventory_jobs
    from cloudoptics.notifications import email
    from cloudoptics.recommendations import verification

    carry = fx_service.MAX_CARRY_FORWARD.days
    days = rates.STALE_AFTER_DAYS
    budget = Settings.model_fields["metrics_daily_budget"].default
    retry = stale.stale_alert.retry_strategy
    assert isinstance(retry, procrastinate.RetryStrategy)
    tries = {1: "once", 2: "twice"}[retry.max_attempts]
    backoff = ", ".join(_span(gap) for gap in arch_jobs.BACKOFF[:-1])
    backoff += f" and {_span(arch_jobs.BACKOFF[-1])}"
    cooldown = {"1 hour": "an hour"}[_span(price_source.ATTEMPT_COOLDOWN)]
    limit = email.TIMEOUT
    assert limit.read == limit.write
    connect, pool = limit.connect, limit.pool
    assert connect is not None and pool is not None
    health = _when(connector_jobs, connector_jobs.health_check)
    every = int(health.split()[1])
    (sweep, sweep_hour, *_), _ = _cron(ourside, ourside.sweep)
    assert sweep.startswith("*/") and sweep_hour == "*"
    week, day = ourside.WARN_DAYS
    gap = int(sweep[2:])
    working_for = {timedelta(days=1): "a day"}[ourside.WORKING_FOR]
    verify_within = _span(verification.VERIFY_WITHIN)
    return [
        ("RB-32", f"`not_verified` after {verify_within} without it"),
        (
            "RB-32",
            f"ends `expired` {verification.RULE_CHANGED_FOR.days} days after it was marked done",
        ),
        ("RB-27", f"`fx:fx.stale_alert` runs {_when(stale, stale.stale_alert)} (queue"),
        ("RB-27", f"`fx:fx.fetch`, {_when(feed, feed.fetch)}, only with"),
        ("RB-27", f"the job is tried {tries} more, {retry.wait // 60} minutes apart"),
        (
            "RB-28",
            f"`costmap:catalogue.verify_prices` | {_when(deploy_jobs, deploy_jobs.verify_prices)}:",
        ),
        ("RB-28", f"`costmap:catalogue.freshness` | {_when(deploy_jobs, deploy_jobs.freshness)}:"),
        (
            "RB-28",
            f"`costmap:pricing.spot_history` | {_when(deploy_jobs, deploy_jobs.spot_history)} |",
        ),
        (
            "RB-28",
            f"`costmap:pricing.missing_refs` | {_when(deploy_jobs, deploy_jobs.missing_prices)}:",
        ),
        ("RB-28", f"last verified more than {catalogue.FRESH_DAYS} days ago"),
        ("RB-28", f"again after {backoff} if the fetch fails"),
        (
            "RB-28",
            f"The moves job's own retries after {backoff} are for a fetch that could not run",
        ),
        ("RB-28", f"tries again by itself after {backoff}"),
        ("RB-28", f"is not asked for again for {cooldown}"),
        ("RB-28", f"the region planner {cooldown} after the failed ask"),
        ("RB-28", f"open it again {cooldown} after a failed ask"),
        (
            "RB-29",
            f"about {2 * connect + pool:g} seconds to connect ({connect:g} for the connection "
            f"itself, {connect:g} more for TLS, {pool:g} to get a connection from the pool), "
            f"{limit.read:g} seconds for each read or write, and no total",
        ),
        (
            "RB-32",
            f"`inventory:inventory.poll`, {_when(inventory_jobs, inventory_jobs.poll)}, then",
        ),
        (
            "RB-32",
            f"`costmap:costmap.build_sweep` ({_when(costmap_jobs, costmap_jobs.build_sweep)})",
        ),
        (
            "RB-33",
            "provisional costs at most every "
            f"{_span(explorer.MIN_REFRESH_INTERVAL)} per connection; commitments at most every "
            f"{_span(commitments.MIN_EXPLORER_INTERVAL)} per connection",
        ),
        ("RB-34", f"(the health check runs {health.split(' at ')[0]})"),
        ("RB-34", f"not checked for more than {every + 1} hours"),
        ("RB-34", f"now() - interval '{every + 1} hours'"),
        ("RB-27", f"is more than {stale.STALE_AFTER} working days old"),
        ("RB-27", f"(stale when more than {stale.STALE_AFTER})"),
        ("RB-27", f"for up to {carry} days"),
        ("RB-27", f"After {carry} days that currency has no rate"),
        ("RB-27", f"more than {_pct(fx_service.WARN_CHANGE)}% away from the previous manual rate"),
        ("RB-27", f"A move of more than {_pct(fx_service.SECOND_ADMIN_CHANGE)}%"),
        (
            "RB-28",
            f"fetches up to {deploy_jobs.MISSING_REFS_MAX} prices that reports of the last "
            f"{deploy_jobs.MISSING_REFS_DAYS} days lacked",
        ),
        ("RB-28", f"last fetched more than {days} days ago (`STALE_AFTER_DAYS`"),
        (
            "RB-28",
            f"asked for in the last {price_source.LISTED_ASKED_DAYS} days (`LISTED_ASKED_DAYS`), "
            f"at most {price_source.MAX_WIDEN_REFS} of them (`MAX_WIDEN_REFS`)",
        ),
        (
            "RB-28",
            f"not asked for in {price_source.LISTED_ASKED_DAYS} days, or past the "
            f"{price_source.MAX_WIDEN_REFS})",
        ),
        ("RB-28", f"past the {price_source.MAX_WIDEN_REFS} it fetches"),
        ("RB-28", f"Spot follows the same {days} days"),
        ("RB-28", f"A price past {days} days stays refused"),
        ("RB-28", f"past the {days}-day rule"),
        ("RB-28", f"(stale after {days} days too)"),
        ("RB-29", f"gets {email.SEND_TIMEOUT_S:g} seconds in all"),
        ("RB-33", f"${validation.CE_CALL_COST_USD:.2f} a call (`CE_CALL_COST_USD`)"),
        ("RB-33", f"(default {budget:,}, about"),
        ("RB-33", f"(default {budget:,} a day)"),
        ("RB-33", f"at least {profile_jobs.MIN_CAP:,}"),
        ("RB-33", f"at most {workloads.WORKLOAD_CEILING} workloads per connection"),
        ("RB-33", f"at most {guardrails_aws.MAX_BUDGETS_INSPECTED} budgets inspected per check"),
        ("RB-33", f"up to {deploy_routes.LIMIT_FACTOR} times the planned monthly reads"),
        ("RB-34", f"In the certificate's last {rolesanywhere.EXPIRY_WARNING.days} days"),
        ("RB-34", f"Every {sweep[2:]} minutes the worker's `connectors:ourside.sweep`"),
        (
            "RB-34",
            "refusals (the sweep's, the checks' or the renewals') going back at least "
            f"{_span(ourside.PERSIST)}",
        ),
        ("RB-34", f"A failure that heals within about {_span(ourside.PERSIST)}"),
        (
            "RB-34",
            f"{ourside.FAILED_SWEEPS} sweeps in a row whose own call failed, refused or no answer "
            f"in any mix ({(ourside.FAILED_SWEEPS - 1) * gap} minutes from the first)",
        ),
        (
            "RB-34",
            f"normally within {(ourside.FAILED_SWEEPS - 1) * gap} to {ourside.FAILED_SWEEPS * gap} "
            f"minutes of its start, from about {(ourside.FAILED_SWEEPS - 2) * gap} when a sweep "
            f"runs late or a stalled one is queued again just before the next, and "
            f"{(ourside.FAILED_SWEEPS + 1) * gap} with one sweep missed",
        ),
        ("RB-34", f"`Our own AWS access is working again (RB-34)`, due for {working_for}"),
        ("RB-34", f"whether it ran in the last {2 * gap} minutes (two sweeps)"),
        ("RB-34", f"now() - interval '{2 * gap} minutes'"),
        (
            "RB-34",
            f"Staff email lines are kept {ourside.LINES_KEEP.days} days, the alert's other rows "
            f"{ourside.KEEP.days} days",
        ),
        ("RB-34", f"(RB-34)` {week} days before it expires and one"),
        ("RB-34", f"(RB-34)` {day} day before"),
    ]


def test_every_threshold_written_is_the_codes() -> None:
    from cloudoptics.costmap.options import rates

    missing = [(rb, words) for rb, words in thresholds() if words not in runbook(rb)]
    assert not missing, missing
    # P1 and P2 apply the same rule in SQL.
    assert runbook("RB-28").count(f"::date - {rates.STALE_AFTER_DAYS} AS stale") == 2
