"""docs/11g RB-27 to RB-34, the runbooks RB-07 listed: what they tell an operator to run works.

- Every SQL block runs as written, as the role its first line names (``app role`` or ``owner``),
  on seeded data, inside a read-only transaction (no block writes), and returns the columns
  and rows the runbook says.
- The console snippets run as written against the same database: P6 and K3 queue their jobs
  once each, E2 prints Postmark's status and never the token, A3 never prints a secret.
- Every setting, switch, GitHub name, task, code constant and log line the runbooks name
  exists in the code.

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

    # RB-28: one service and Region fetched 40 days ago (stale), one today; Spot; two weekly
    # checks, the newer with one option that couldn't be priced; the planner's asks.
    price = (
        "INSERT INTO aws_price_rate (service, region, sku, term, unit, usd, version, "
        "publication_date, effective_date, fetched_at) VALUES (%s, %s, 'SKU1', 'OnDemand', 'Hrs', "
        "0.1, 'v1', now(), now(), now() - %s::interval)"
    )
    conn.execute(price, ("AmazonEC2", "eu-west-2", "40 days"))
    conn.execute(price, ("AWSLambda", "eu-west-2", "1 hour"))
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


def run_block(db: Seeded, role: str, block: str) -> tuple[list[str], list[tuple[Any, ...]]]:
    """The block as written (placeholders filled), statement by statement on one connection, in
    one read-only transaction, as ``role``. The last statement's columns and rows."""
    filled = block.replace("<tenant-id>", db.tenant)
    assert not re.search(r"<[a-z][a-z-]*>", filled), filled
    with psycopg.connect(db.owner if role == "owner" else db.app) as conn:
        conn.read_only = True
        cur = conn.cursor()
        for statement in statements(filled):
            cur.execute(statement)  # a runbook's own SQL, as written
        assert cur.description is not None
        names = [c.name for c in cur.description]
        rows = cur.fetchall()
        conn.rollback()
    return names, rows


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
    assert [(r[0], r[1], r[3]) for r in rows] == [
        ("AmazonEC2", "eu-west-2", True),
        ("AWSLambda", "eu-west-2", False),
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


#: Each block's columns, in order, and what its rows must be on the seeded data.
EXPECTED: dict[str, tuple[list[str], Check]] = {
    "F1": (["currency", "basis", "rate", "rate_date", "working_days"], _f1),
    "F2": (["id", "status", "attempts", "queued_at", "last_event"], _f2),
    "F3": (["lagos_date", "occurred_at", "stale_rates", "sent", "owners"], _f3),
    "P1": (["service", "region", "newest_fetch", "stale"], _p1),
    "P2": (["region", "fetched_at", "stale"], _p2),
    "P3": (["run_at", "region", "option_id", "reason"], _p3),
    "P4": (["service", "region", "outcome", "prices", "latest"], _p4),
    "P5": (["id", "task_name", "attempts", "failed_at"], _p5),
    "E1": (["kind", "status", "error_kind", "emails", "latest"], _e1),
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
    "connectors/validation.py": {"CE_CALL_COST_USD"},
    "costmap/graph.py": {"GRAPH_VERSION"},
    "costmap/costs.py": {"COST_VERSION"},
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
            assert re.search(rf"^{n} = ", (SRC / module).read_text(encoding="utf-8"), re.M), n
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


def test_every_task_named_is_registered() -> None:
    from cloudoptics.platform.jobs import get_job_app

    named = set(re.findall(r"\b([a-z_]+:[a-z_]+\.[a-z_.]+)\b", section()))
    assert "fx:fx.stale_alert" in named
    # get_job_app() is cached. A test that clears the cache builds it again, and procrastinate
    # prefixes each blueprint's namespace once more on every build (Blueprint.add_tasks_from),
    # so read each name as the worker, which builds the app once, has it.
    registered = set()
    for name in get_job_app().tasks:
        *spaces, task = name.split(":")
        if spaces:  # procrastinate's own tasks have no namespace
            assert len(set(spaces)) == 1, name
            registered.add(f"{spaces[0]}:{task}")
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
    (
        "`budget alert <id> not sent: <error>`",
        "budgets/service.py",
        "budget alert %s not sent: %s",
    ),
    (
        "`anomaly alert for <tenant> not sent: <error>`",
        "anomalies/service.py",
        "anomaly alert for %s not sent: %s",
    ),
    (
        "`weekly digest for <tenant> not sent: <error>`",
        "reporting/digest.py",
        "weekly digest for %s not sent: %s",
    ),
    (
        "`connection alert for <connection> not sent: <error>`",
        "notifications/alerts.py",
        "connection alert for %s not sent: %s",
    ),
    (
        "`commitment expiry alert for <tenant> not sent: <error>`",
        "commitments/service.py",
        "commitment expiry alert for %s not sent: %s",
    ),
    (
        "`credits alert for <tenant> not sent: <type>`",
        "credits/alerts.py",
        "credits alert for %s not sent: %s",
    ),
    (
        "`assignment email not sent: <error>`",
        "recommendations/notify.py",
        "assignment email not sent: %s",
    ),
    ("`deletion email not sent: <type>`", "privacy/service.py", "deletion email not sent: %s"),
    (
        "`billing alert <reason> not sent (<type>)`",
        "billing/outbox.py",
        "billing alert %s not sent (%s)",
    ),
    (
        "`costmap build request <id> email not sent (<type>)`",
        "costmap/jobs.py",
        "costmap build request %s email not sent (%s)",
    ),
    (
        "`weekly review email for tenant <id>: no clear answer (<type>), so it may have been sent; "
        "it is not sent again`",
        "notifications/email.py",
        "%s email %s: no clear answer (%s), so it may have been sent; it is not sent again",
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
]


@pytest.mark.parametrize(("quoted", "module", "code"), MESSAGES)
def test_each_message_quoted_is_the_codes(quoted: str, module: str, code: str) -> None:
    assert quoted in section()
    if module.startswith("apps/"):
        assert code in (ROOT / module).read_text(encoding="utf-8")
    else:
        assert code in _strings(SRC / module)


def test_procrastinates_failure_line_is_as_quoted() -> None:
    """RB-27, RB-28 and RB-34 quote the line Procrastinate logs when a job ends failed."""
    import procrastinate.worker

    source = Path(procrastinate.worker.__file__).read_text(encoding="utf-8")
    assert 'f"Job {context.job.call_string} ended with status: {log_title}, "' in source
    assert '"job_error", "Error"' in source
    assert "ended with status: Error, …`" in section()
