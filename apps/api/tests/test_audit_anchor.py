"""The daily audit anchor (audit/anchor.py, ADR-037, migration 0091).

Every chain's head (chain, last id, ``row_hash``) is written once a day to an S3 bucket with
Object Lock in compliance mode, and each run first checks every chain against the newest
anchor: a chain that does not verify, or whose anchored row is changed or gone, is logged at
ERROR and keeps its anchored head in the new anchor. S3 is a fake with the documented
ListObjectsV2, GetObject and PutObject shapes (Amazon S3 API Reference, read 26 Dec 2026).
"""

from __future__ import annotations

import io
import json
import logging
import secrets
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
from alembic import command
from botocore.exceptions import ClientError, EndpointConnectionError
from conftest import ADMIN_URL, _with_db
from test_drift_migration import plain_owner

from cloudoptics.audit import anchor
from cloudoptics.audit import log as audit
from cloudoptics.platform.db import get_engine, get_sessionmaker, scheduler_scope, scope
from cloudoptics.platform.jobs import get_job_app
from cloudoptics.platform.settings import get_settings

Sql = Callable[..., list[tuple[object, ...]]]
BUCKET = "anchors-test"
DAY_1 = datetime(2027, 1, 4, 3, 17, tzinfo=UTC)
DAY_2 = datetime(2027, 1, 5, 3, 17, tzinfo=UTC)
DAY_3 = datetime(2027, 1, 6, 3, 17, tzinfo=UTC)


class FakeS3:
    """ListObjectsV2 (pages of ``page`` keys, ascending), GetObject and PutObject. Every call
    checks that the app holds no database connection (ADR-029 §8)."""

    def __init__(self, page: int = 1000) -> None:
        self.objects: dict[str, bytes] = {}
        self.puts: list[dict[str, Any]] = []
        self.page = page

    def _no_connection_held(self) -> None:
        assert get_engine().pool.checkedout() == 0, "S3 called while a connection is held"

    def list_objects_v2(self, **kw: Any) -> dict[str, Any]:
        self._no_connection_held()
        assert kw["Bucket"] == BUCKET
        keys = sorted(k for k in self.objects if k.startswith(kw["Prefix"]))
        start = int(kw.get("ContinuationToken", 0))
        chunk = keys[start : start + self.page]
        page: dict[str, Any] = {"IsTruncated": start + self.page < len(keys)}
        if chunk:
            page["Contents"] = [{"Key": k, "Size": len(self.objects[k])} for k in chunk]
        if page["IsTruncated"]:
            page["NextContinuationToken"] = str(start + self.page)
        return page

    def get_object(self, **kw: Any) -> dict[str, Any]:
        self._no_connection_held()
        return {"Body": io.BytesIO(self.objects[kw["Key"]])}

    def put_object(self, **kw: Any) -> dict[str, Any]:
        self._no_connection_held()
        assert kw["Key"] not in self.objects, "Object Lock: an anchor is never overwritten"
        self.puts.append(kw)
        self.objects[kw["Key"]] = kw["Body"]
        return {}

    def anchor(self, key: str) -> dict[str, Any]:
        return json.loads(self.objects[key])  # type: ignore[no-any-return]


@pytest.fixture
def s3(app: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeS3]:
    fake = FakeS3()
    monkeypatch.setattr(get_settings(), "audit_anchor_bucket", BUCKET)
    monkeypatch.setattr(anchor, "_store", lambda: fake)
    yield fake


async def chain(entries: int = 3) -> str:
    """A workspace chain of ``entries`` rows, written as the app writes them."""
    tenant = uuid.uuid4()
    for n in range(entries):
        async with get_sessionmaker()() as s, s.begin():
            await scope(s, tenant_id=tenant)
            await audit.record(
                s,
                tenant_id=tenant,
                actor=audit.Actor(type="system"),
                action="test.anchor",
                after={"n": n},
            )
    return str(tenant)


def head(owner_sql: Sql, tenant: str) -> dict[str, Any]:
    [(last_id, row_hash)] = owner_sql(
        "SELECT id, row_hash FROM audit_log WHERE tenant_id = %s ORDER BY id DESC LIMIT 1", tenant
    )
    return {"lastId": last_id, "rowHash": bytes(row_hash).hex()}  # type: ignore[arg-type]


def rewrite(owner_sql: Sql, tenant: str) -> None:
    """Changes the first row and recomputes every later hash: the chain verifies on its own,
    and only the anchor shows the change."""
    rows = owner_sql(
        "SELECT id, tenant_id, actor_type, actor_id, action, target_type, target_id, before, "
        "after, occurred_at FROM audit_log WHERE tenant_id = %s ORDER BY id",
        tenant,
    )
    prev: bytes | None = None
    for i, r in enumerate(rows):
        action = "test.rewritten" if i == 0 else r[4]
        rec = {
            "tenant_id": str(r[1]),
            "actor_type": r[2],
            "actor_id": str(r[3]) if r[3] else None,
            "action": action,
            "target_type": r[5],
            "target_id": r[6],
            "before": r[7],
            "after": r[8],
            "occurred_at": r[9].astimezone(UTC).isoformat(),  # type: ignore[attr-defined]
        }
        row_hash = audit._row_hash(prev, rec)
        owner_sql(
            "UPDATE audit_log SET action = %s, prev_hash = %s, row_hash = %s WHERE id = %s",
            action,
            prev,
            row_hash,
            r[0],
        )
        prev = row_hash


async def verifies(tenant: str) -> bool:
    async with get_sessionmaker()() as s, s.begin():
        await scope(s, tenant_id=uuid.UUID(tenant))
        return await audit.verify_chain(s, uuid.UUID(tenant))


async def test_off_without_a_bucket(
    app: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(get_settings(), "audit_anchor_bucket", "")
    monkeypatch.setattr(anchor, "_store", lambda: pytest.fail("no bucket: S3 is not called"))
    caplog.set_level(logging.INFO, logger="cloudoptics.audit.anchor")
    assert await anchor.run(DAY_1) is None
    assert caplog.messages == ["audit anchor off: CLOUDOPTICS_AUDIT_ANCHOR_BUCKET is not set"]


async def test_the_first_anchor_records_every_chain_head(s3: FakeS3, owner_sql: Sql) -> None:
    a, b = await chain(2), await chain(3)
    outcome = await anchor.run(DAY_1)
    assert outcome is not None and outcome.key == "audit-anchors/2027-01-04T031700Z.json"
    assert a not in outcome.not_matching and b not in outcome.not_matching
    [put] = s3.puts
    assert put["Bucket"] == BUCKET and put["ContentType"] == "application/json"
    assert put["ChecksumAlgorithm"] == "SHA256"  # Object Lock needs an integrity header
    written = s3.anchor(put["Key"])
    assert written["format"] == 1 and written["writtenAt"] == "2027-01-04T03:17:00+00:00"
    assert written["chains"][a] == head(owner_sql, a)
    assert written["chains"][b] == head(owner_sql, b)


async def test_the_platform_chain_is_anchored_and_a_change_to_it_is_reported(
    s3: FakeS3, owner_sql: Sql, caplog: pytest.LogCaptureFixture
) -> None:
    """The platform chain is read in the staff console's scope, the only one that shows it."""
    async with get_sessionmaker()() as s, s.begin():
        await audit.record(
            s, tenant_id=None, actor=audit.Actor(type="system"), action="test.anchor"
        )
    [(last_id, row_hash)] = owner_sql(
        "SELECT id, row_hash FROM audit_log WHERE tenant_id IS NULL ORDER BY id DESC LIMIT 1"
    )
    outcome = await anchor.run(DAY_1)
    assert outcome is not None and "platform" not in outcome.not_matching
    anchored = {"lastId": last_id, "rowHash": bytes(row_hash).hex()}  # type: ignore[arg-type]
    assert s3.anchor(outcome.key or "")["chains"]["platform"] == anchored

    # The anchored row is changed and its hash recomputed: the chain still verifies.
    [r] = owner_sql(
        "SELECT actor_type, actor_id, target_type, target_id, before, after, occurred_at, "
        "prev_hash FROM audit_log WHERE id = %s",
        last_id,
    )
    rec = {
        "tenant_id": None,
        "actor_type": r[0],
        "actor_id": str(r[1]) if r[1] else None,
        "action": "test.rewritten",
        "target_type": r[2],
        "target_id": r[3],
        "before": r[4],
        "after": r[5],
        "occurred_at": r[6].astimezone(UTC).isoformat(),  # type: ignore[attr-defined]
    }
    changed = audit._row_hash(bytes(r[7]) if r[7] else None, rec)  # type: ignore[arg-type]
    owner_sql(
        "UPDATE audit_log SET action = 'test.rewritten', row_hash = %s WHERE id = %s",
        changed,
        last_id,
    )
    try:
        caplog.set_level(logging.ERROR, logger="cloudoptics.audit.anchor")
        outcome = await anchor.run(DAY_2)
        assert outcome is not None and "platform" in outcome.not_matching
        assert [m for m in caplog.messages if "platform" in m] == [
            f"audit chain platform does not match: the row with id {last_id} of anchor "
            "audit-anchors/2027-01-04T031700Z.json is changed or gone"
        ]
    finally:
        owner_sql(
            "UPDATE audit_log SET action = 'test.anchor', row_hash = %s WHERE id = %s",
            row_hash,
            last_id,
        )


async def test_a_chain_rewritten_after_its_anchor_fails_every_day_until_looked_at(
    s3: FakeS3, owner_sql: Sql, caplog: pytest.LogCaptureFixture
) -> None:
    tenant = await chain(3)
    await anchor.run(DAY_1)
    anchored = s3.anchor("audit-anchors/2027-01-04T031700Z.json")["chains"][tenant]

    rewrite(owner_sql, tenant)
    assert await verifies(tenant), "the rewritten chain verifies on its own"
    caplog.set_level(logging.INFO, logger="cloudoptics.audit.anchor")
    outcome = await anchor.run(DAY_2)
    assert outcome is not None and tenant in outcome.not_matching
    [error] = [r for r in caplog.records if r.levelname == "ERROR" and tenant in r.getMessage()]
    assert error.getMessage() == (
        f"audit chain {tenant} does not match: the row with id {anchored['lastId']} of anchor "
        "audit-anchors/2027-01-04T031700Z.json is changed or gone"
    )
    # The new anchor keeps the head known good, so the next day fails again.
    assert s3.anchor("audit-anchors/2027-01-05T031700Z.json")["chains"][tenant] == anchored
    assert head(owner_sql, tenant) != anchored
    outcome = await anchor.run(DAY_3)
    assert outcome is not None and tenant in outcome.not_matching


async def test_rows_appended_after_the_anchor_match(s3: FakeS3, owner_sql: Sql) -> None:
    tenant = await chain(2)
    await anchor.run(DAY_1)
    async with get_sessionmaker()() as s, s.begin():
        await scope(s, tenant_id=uuid.UUID(tenant))
        await audit.record(
            s, tenant_id=uuid.UUID(tenant), actor=audit.Actor(type="system"), action="test.more"
        )
    outcome = await anchor.run(DAY_2)
    assert outcome is not None and tenant not in outcome.not_matching
    assert s3.anchor(outcome.key or "")["chains"][tenant] == head(owner_sql, tenant)


async def test_a_chain_that_does_not_verify_fails(
    s3: FakeS3, owner_sql: Sql, caplog: pytest.LogCaptureFixture
) -> None:
    tenant = await chain(2)
    owner_sql(
        "UPDATE audit_log SET action = 'test.changed' WHERE id = "
        "(SELECT min(id) FROM audit_log WHERE tenant_id = %s)",
        tenant,
    )
    caplog.set_level(logging.ERROR, logger="cloudoptics.audit.anchor")
    outcome = await anchor.run(DAY_1)
    assert outcome is not None and tenant in outcome.not_matching
    assert f"audit chain {tenant} does not match: it does not verify" in caplog.messages
    assert tenant not in s3.anchor(outcome.key or "")["chains"]


async def test_an_anchored_chain_gone_from_the_database_fails(s3: FakeS3) -> None:
    gone = str(uuid.uuid4())
    s3.objects["audit-anchors/2027-01-03T031700Z.json"] = json.dumps(
        {"format": 1, "writtenAt": "x", "chains": {gone: {"lastId": 1, "rowHash": "ab" * 32}}}
    ).encode()
    outcome = await anchor.run(DAY_1)
    assert outcome is not None and gone in outcome.not_matching
    assert s3.anchor(outcome.key or "")["chains"][gone] == {"lastId": 1, "rowHash": "ab" * 32}


async def test_the_newest_anchor_is_found_across_pages(s3: FakeS3, owner_sql: Sql) -> None:
    s3.page = 2
    tenant = await chain(2)
    good = head(owner_sql, tenant)
    stale = {"lastId": good["lastId"], "rowHash": "00" * 32}
    for day, chains in (("01", {tenant: stale}), ("02", {tenant: stale}), ("03", {tenant: good})):
        s3.objects[f"audit-anchors/2027-01-{day}T031700Z.json"] = json.dumps(
            {"format": 1, "writtenAt": "x", "chains": chains}
        ).encode()
    s3.objects["audit-anchors/notes.txt"] = b"not an anchor"
    outcome = await anchor.run(DAY_1)
    assert outcome is not None and tenant not in outcome.not_matching


@pytest.mark.parametrize(
    "key",
    [
        "audit-anchors/manual-accept.json",
        "audit-anchors/9999-12-31T235959Z.json",
        "audit-anchors/2027-01-04T031701Z.json",  # one second after the run
        "audit-anchors/sub/2027-01-03T031800Z.json",
        "audit-anchors/2027-01-03T031800Z.json.json",
        "audit-anchors/2027-13-03T031800Z.json",
        "audit-anchors/2027-01-03t031800z.json",
        "audit-anchors/2027-01-03T031800Z.JSON",
        "audit-anchors/2027-01-03T031800Z.json\nsecond line",
    ],
    ids=[
        "name",
        "year-9999",
        "after-now",
        "folder",
        "suffix",
        "month",
        "case",
        "extension",
        "newline",
    ],
)
async def test_only_keys_in_the_jobs_own_format_count_as_the_newest_anchor(
    s3: FakeS3, owner_sql: Sql, caplog: pytest.LogCaptureFixture, key: str
) -> None:
    """The newest anchor is the latest ``audit-anchors/YYYY-MM-DDTHHMMSSZ.json`` not later than
    the run; any other object under the prefix is left out and logged once."""
    tenant = await chain(2)
    good = head(owner_sql, tenant)
    for k, row_hash in (
        ("audit-anchors/2027-01-03T031700Z.json", good["rowHash"]),
        (key, "00" * 32),
    ):
        s3.objects[k] = json.dumps(
            {"format": 1, "writtenAt": "x", "chains": {tenant: {**good, "rowHash": row_hash}}}
        ).encode()
    caplog.set_level(logging.WARNING, logger="cloudoptics.audit.anchor")
    outcome = await anchor.run(DAY_1)
    assert outcome is not None and tenant not in outcome.not_matching
    assert [m for m in caplog.messages if m.startswith("audit anchor")] == [
        f"audit anchor ignored 1 objects under audit-anchors/ that are not anchors: {key!r}"
    ]


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b'{"format": 2, "chains": {}}',
        b'{"format": 1, "chains": {"not-a-uuid": {"lastId": 1, "rowHash": "' + b"ab" * 32 + b'"}}}',
        b'{"format": 1, "chains": {"platform": {"lastId": "1", "rowHash": "x"}}}',
        b'{"format": 1, "chains": {"platform": {"lastId": 1, "rowHash": "short"}}}',
    ],
    ids=["json", "format", "chain", "id", "hash"],
)
async def test_an_unreadable_newest_anchor_writes_nothing(
    s3: FakeS3, body: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    s3.objects["audit-anchors/2027-01-03T031700Z.json"] = body
    caplog.set_level(logging.ERROR, logger="cloudoptics.audit.anchor")
    outcome = await anchor.run(DAY_1)
    assert outcome is not None and outcome.key is None and s3.puts == []
    [message] = caplog.messages
    assert message.startswith("audit anchor not written: audit-anchors/2027-01-03T031700Z.json")


def _denied(operation: str) -> ClientError:
    return ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "secret-ish detail"}}, operation
    )


@pytest.mark.parametrize(
    ("step", "error", "line"),
    [
        ("list_objects_v2", _denied("ListObjectsV2"), "ClientError AccessDenied on ListObjectsV2"),
        (
            "list_objects_v2",
            ClientError(
                {"Error": {"Code": "PermanentRedirect", "Message": "secret-ish detail"}},
                "ListObjectsV2",
            ),
            "ClientError PermanentRedirect on ListObjectsV2",
        ),
        (
            "list_objects_v2",
            EndpointConnectionError(endpoint_url="https://secret-ish.example"),
            "EndpointConnectionError",
        ),
        ("get_object", _denied("GetObject"), "ClientError AccessDenied on GetObject"),
        ("put_object", _denied("PutObject"), "ClientError AccessDenied on PutObject"),
        ("store", EndpointConnectionError(endpoint_url="https://secret-ish.example"), None),
    ],
    ids=["denied", "region", "connection", "get", "put", "credentials"],
)
async def test_an_s3_failure_is_logged_and_raised(
    s3: FakeS3,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    step: str,
    error: Exception,
    line: str | None,
) -> None:
    """The run fails, and its log line names the error's type and code, never its message."""
    await chain(1)
    s3.objects["audit-anchors/2027-01-03T031700Z.json"] = b'{"format": 1, "chains": {}}'

    def fail(**_: Any) -> Any:
        raise error

    if step == "store":
        monkeypatch.setattr(anchor, "_store", lambda: fail())
    else:
        monkeypatch.setattr(s3, step, fail)
    caplog.set_level(logging.INFO, logger="cloudoptics.audit.anchor")
    with pytest.raises(type(error)):
        await anchor.run(DAY_1)
    expected = line or "EndpointConnectionError"
    assert [m for m in caplog.messages if m.startswith("audit anchor")] == [
        f"audit anchor not written: {expected}"
    ]
    assert not any("secret-ish" in m for m in caplog.messages)
    assert all(r.exc_info is None for r in caplog.records)


def test_the_job_runs_daily() -> None:
    crons = {p.task.name: p.cron for p in get_job_app().periodic_registry.periodic_tasks.values()}
    assert crons["audit:audit.anchor"] == "17 3 * * *"


# --- Migration 0091 -------------------------------------------------------------------------


def test_0091_lists_the_chains_for_a_table_owner_that_is_not_a_superuser() -> None:
    """On staging the table owner is not a superuser, so FORCE row-level security binds it and
    the SECURITY DEFINER function sees rows only through the owner's own policy."""
    with plain_owner("0086") as (cfg, name):
        command.upgrade(cfg, "0091")
        tenants = [str(uuid.uuid4()) for _ in range(2)]
        with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
            for t in [*tenants, tenants[0], None]:
                conn.execute(
                    "INSERT INTO audit_log (tenant_id, actor_type, action, row_hash) "
                    "VALUES (%s, 'system', 'test', %s)",
                    (t, secrets.token_bytes(32)),
                )
            conn.execute("SET ROLE cloudoptics_app")
            assert conn.execute(str(anchor.CHAIN_TENANTS)).fetchall() == []
            conn.execute("SELECT set_config('app.scheduler', 'on', false)")
            listed = [str(r[0]) for r in conn.execute(str(anchor.CHAIN_TENANTS)).fetchall()]
            assert listed == sorted(tenants)
            conn.execute("SELECT set_config('app.scheduler', '', false)")
            # The app role still reads no workspace's rows outside its scope.
            assert conn.execute("SELECT count(*) FROM audit_log").fetchone() == (0,)
            conn.execute("RESET ROLE")
            command.downgrade(cfg, "0086")
            assert conn.execute("SELECT to_regprocedure('audit_chain_tenants()')").fetchone() == (
                None,
            )
            command.upgrade(cfg, "0091")


def test_reading_the_chains_from_the_app_role(app: Any, owner_sql: Sql) -> None:
    """The app role may call the function, and no other role but the owner; its rows are
    workspace IDs only."""
    rows = owner_sql(
        "SELECT p.prosecdef, pg_get_userbyid(p.proowner) = t.tableowner, "
        "has_function_privilege('cloudoptics_app', p.oid, 'EXECUTE'), "
        "has_function_privilege('public', p.oid, 'EXECUTE'), "
        "pg_get_function_result(p.oid) FROM pg_proc p, pg_tables t "
        "WHERE p.proname = 'audit_chain_tenants' AND t.tablename = 'audit_log'"
    )
    assert rows == [(True, True, True, False, "SETOF uuid")]


async def test_the_chains_are_listed_only_in_the_schedulers_scope(app: Any) -> None:
    """A request's session, scoped to a workspace or to none, lists no chains; the job's
    transaction marks itself with ``scheduler_scope`` (migration 0003)."""
    tenant = await chain(1)
    async with get_sessionmaker()() as s, s.begin():
        assert (await s.execute(anchor.CHAIN_TENANTS)).all() == []
        await scope(s, tenant_id=uuid.UUID(tenant))
        assert (await s.execute(anchor.CHAIN_TENANTS)).all() == []
    async with get_sessionmaker()() as s, s.begin():
        await scheduler_scope(s)
        assert tenant in {str(t) for t in (await s.execute(anchor.CHAIN_TENANTS)).scalars()}
    assert tenant in await anchor._tenant_chains()
