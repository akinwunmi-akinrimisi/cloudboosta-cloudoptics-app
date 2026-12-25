"""Purging old audit entries keeps the hash chain verifiable (ADR-015, ADR-027 §3, decision R4).

Chains are seeded with back-dated entries hashed and linked exactly as ``audit.record`` does
(as the superuser: no app session can back-date). The period comes from ``retention_policy``
(at least 365 days); purges run as the app role through ``audit_purge()``, which writes the
anchor itself; tampering runs as the superuser.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import psycopg
import pytest
from conftest import ADMIN_URL, _with_db
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from cloudoptics.audit import log as audit
from cloudoptics.platform.db import get_sessionmaker, scope

INSERT = (
    "INSERT INTO audit_log (tenant_id, actor_type, actor_id, action, target_type, target_id, "
    "before, after, occurred_at, prev_hash, row_hash) VALUES (%s, 'system', NULL, %s, NULL, "
    "NULL, NULL, %s, %s, %s, %s) RETURNING id"
)
CHAIN = "SELECT id, action, after FROM audit_log WHERE tenant_id = %s ORDER BY id"
NOW = text("SELECT now()")
Policy = Callable[..., None]


@pytest.fixture
def superuser(database: dict[str, str]) -> Iterator[psycopg.Connection]:
    conn = psycopg.connect(_with_db(ADMIN_URL, database["name"]), autocommit=True)
    yield conn
    conn.close()


Seed = Callable[[uuid.UUID, list[float]], list[int]]


@pytest.fixture
def seed(superuser: psycopg.Connection) -> Seed:
    """Append entries ``days`` old (in that order) to a workspace's chain; their ids."""

    def run(tenant: uuid.UUID, days: list[float]) -> list[int]:
        now = superuser.execute("SELECT now()").fetchone()[0]  # type: ignore[index]
        head = superuser.execute(
            "SELECT row_hash FROM audit_log WHERE tenant_id = %s ORDER BY id DESC LIMIT 1",
            (tenant,),
        ).fetchone()
        prev = bytes(head[0]) if head else None
        ids = []
        for n, age in enumerate(days):
            at = now - timedelta(days=age)
            after = {"n": n}
            digest = audit._row_hash(prev, _record(tenant, after, at))
            row = superuser.execute(
                INSERT, (tenant, "test.entry", json.dumps(after), at, prev, digest)
            ).fetchone()
            ids.append(int(row[0]))  # type: ignore[index]
            prev = digest
        return ids

    return run


def _record(tenant: uuid.UUID | None, after: dict[str, Any], at: Any) -> dict[str, Any]:
    return {
        "tenant_id": str(tenant) if tenant else None,
        "actor_type": "system",
        "actor_id": None,
        "action": "test.entry",
        "target_type": None,
        "target_id": None,
        "before": None,
        "after": after,
        "occurred_at": at.astimezone(UTC).isoformat(),
    }


async def _purge(tenant: uuid.UUID, *, apply: bool = True) -> audit.PurgeResult:
    async with get_sessionmaker()() as s, s.begin():
        await scope(s, tenant_id=tenant)
        return await audit.purge(s, tenant, apply=apply)


async def _verified(tenant: uuid.UUID) -> bool:
    async with get_sessionmaker()() as s, s.begin():
        await scope(s, tenant_id=tenant)
        return await audit.verify_chain(s, tenant)


@pytest.fixture
async def owner(database: dict[str, str]) -> AsyncIterator[AsyncSession]:
    """A superuser session in a transaction that is rolled back."""
    engine = create_async_engine(database["owner"])
    async with engine.connect() as conn:
        trans = await conn.begin()
        yield AsyncSession(bind=conn)
        await trans.rollback()
    await engine.dispose()


async def test_3a_4_verification_passes_after_a_purge(  # type: ignore[no-untyped-def]
    app, seed, superuser, retention_policy: Policy
) -> None:
    retention_policy("audit", days=365)
    t = uuid.uuid4()
    ids = seed(t, [800, 600, 500, 10, 1])
    assert await _verified(t)

    result = await _purge(t)

    assert (result.status, result.count, result.through_id) == ("removed", 3, ids[2])
    rows = superuser.execute(CHAIN, (t,)).fetchall()
    assert [r[0] for r in rows[:-1]] == ids[3:]
    anchor = rows[-1]
    assert anchor[1] == audit.PURGE_ACTION
    assert {k: anchor[2][k] for k in ("throughId", "count", "totalPurged")} == {
        "throughId": ids[2],
        "count": 3,
        "totalPurged": 3,
    }
    # The anchor's cutoff is the policy's period, not anything the caller chose.
    older = datetime.fromisoformat(anchor[2]["olderThan"])
    age = superuser.execute("SELECT now() - %s", (older,)).fetchone()[0]  # type: ignore[index]
    assert timedelta(days=365) <= age < timedelta(days=365, minutes=5)
    assert await _verified(t)


async def test_3a_4_purges_accumulate_and_the_newest_anchor_rules(  # type: ignore[no-untyped-def]
    app, seed, superuser, retention_policy: Policy
) -> None:
    t = uuid.uuid4()
    ids = seed(t, [900, 700, 600, 450, 400, 10])
    retention_policy("audit", days=650)
    first = await _purge(t)
    assert (first.count, first.through_id) == (2, ids[1])
    retention_policy("audit", days=420)
    second = await _purge(t)
    assert (second.status, second.count, second.through_id) == ("removed", 2, ids[3])
    rows = superuser.execute(CHAIN, (t,)).fetchall()
    # The first anchor is younger than the cutoff, so it stays, after entries 400 and 10.
    assert [r[0] for r in rows[:2]] == ids[4:]
    assert [r[1] for r in rows[2:]] == [audit.PURGE_ACTION, audit.PURGE_ACTION]
    assert rows[-1][2]["totalPurged"] == 4
    assert await _verified(t)


async def test_3a_4_tampering_after_a_purge_is_detected(  # type: ignore[no-untyped-def]
    app, seed, superuser, owner, retention_policy: Policy
) -> None:
    retention_policy("audit", days=365)
    t = uuid.uuid4()
    ids = seed(t, [800, 700, 10, 5])
    await _purge(t)
    anchor_id = superuser.execute(CHAIN, (t,)).fetchall()[-1][0]
    assert await audit.verify_chain(owner, t)

    cases = {
        "kept entry changed": ("UPDATE audit_log SET action = 'x' WHERE id = :id", ids[2]),
        "kept entry removed": ("DELETE FROM audit_log WHERE id = :id", ids[3]),
        "first kept entry removed": ("DELETE FROM audit_log WHERE id = :id", ids[2]),
        "anchor removed": ("DELETE FROM audit_log WHERE id = :id", anchor_id),
        "anchor hash changed": (
            "UPDATE audit_log SET after = jsonb_set(after, '{throughHash}', "
            "to_jsonb(repeat('00', 32))) WHERE id = :id",
            anchor_id,
        ),
        "anchor points earlier": (
            "UPDATE audit_log SET after = jsonb_set(after, '{throughId}', "
            "to_jsonb((after->>'throughId')::bigint - 1)) WHERE id = :id",
            anchor_id,
        ),
        "anchor count changed": (
            "UPDATE audit_log SET after = jsonb_set(after, '{count}', '1') WHERE id = :id",
            anchor_id,
        ),
        "anchor cutoff changed": (
            "UPDATE audit_log SET after = jsonb_set(after, '{olderThan}', '\"2001-01-01\"') "
            "WHERE id = :id",
            anchor_id,
        ),
        "anchor field malformed": (
            "UPDATE audit_log SET after = jsonb_set(after, '{throughId}', '\"x\"') WHERE id = :id",
            anchor_id,
        ),
        # A removed entry put back (or one forged into the purged range).
        "entry inside the purged range": (
            "INSERT INTO audit_log (id, tenant_id, actor_type, action, occurred_at, row_hash) "
            "SELECT :id, tenant_id, 'system', 'test.entry', occurred_at, row_hash "
            "FROM audit_log WHERE id = (SELECT min(id) FROM audit_log WHERE tenant_id = :t)",
            ids[0],
        ),
    }
    for name, (sql, row_id) in cases.items():
        await owner.execute(text("SAVEPOINT tamper"))
        await owner.execute(text(sql), {"id": row_id, "t": t})
        assert not await audit.verify_chain(owner, t), name
        await owner.execute(text("ROLLBACK TO SAVEPOINT tamper"))
    assert await audit.verify_chain(owner, t)


@pytest.mark.parametrize(("caller", "table"), [(False, False), (True, True), (False, True)])
async def test_3a_4_a_dry_run_only_counts(  # type: ignore[no-untyped-def]
    app, seed, superuser, retention_policy: Policy, caller: bool, table: bool
) -> None:
    """Either dry run (the caller's ``apply=False`` or the table's ``dry_run``) only counts."""
    retention_policy("audit", days=365, dry_run=table)
    t = uuid.uuid4()
    ids = seed(t, [800, 700, 10])
    result = await _purge(t, apply=caller)
    assert (result.status, result.count, result.through_id) == ("counted", 2, ids[1])
    assert [r[0] for r in superuser.execute(CHAIN, (t,)).fetchall()] == ids


async def test_3a_4_the_cutoff_is_the_policy_period_exactly(owner) -> None:  # type: ignore[no-untyped-def]
    """In one transaction (so now() is fixed): an entry exactly the period old is kept, one a
    microsecond older goes."""
    s = owner
    t = uuid.uuid4()
    await s.execute(
        text(
            "UPDATE retention_policy SET enabled = true, dry_run = false, period_days = 400 "
            "WHERE data_class = 'audit'"
        )
    )
    cut = (await s.execute(text("SELECT now() - interval '400 days'"))).scalar_one()
    prev = None
    ids = []
    for n, at in enumerate([cut - timedelta(microseconds=1), cut, cut + timedelta(days=1)]):
        digest = audit._row_hash(prev, _record(t, {"n": n}, at))
        ids.append(
            (
                await s.execute(
                    text(
                        "INSERT INTO audit_log (tenant_id, actor_type, action, after, "
                        "occurred_at, prev_hash, row_hash) VALUES (:t, 'system', 'test.entry', "
                        "CAST(:a AS jsonb), :at, :p, :h) RETURNING id"
                    ),
                    {"t": t, "a": json.dumps({"n": n}), "at": at, "p": prev, "h": digest},
                )
            ).scalar_one()
        )
        prev = digest
    row = (
        await s.execute(
            text("SELECT outcome, affected, through_id FROM audit_purge(:t, false)"), {"t": t}
        )
    ).one()
    assert tuple(row) == ("counted", 1, ids[0])
    chains = {r[0] for r in await s.execute(text("SELECT tenant_id FROM audit_retention_chains()"))}
    assert t in chains


async def test_3a_4_only_the_oldest_unbroken_stretch_goes(  # type: ignore[no-untyped-def]
    app, seed, superuser, retention_policy: Policy
) -> None:
    """Entries are in id order, not always in time order (a clock step back): an old entry
    after a young one stays, so the kept part is still one unbroken chain."""
    retention_policy("audit", days=365)
    t = uuid.uuid4()
    ids = seed(t, [800, 10, 700])
    result = await _purge(t)
    assert (result.status, result.count, result.through_id) == ("removed", 1, ids[0])
    assert [r[0] for r in superuser.execute(CHAIN, (t,)).fetchall()][:2] == ids[1:]
    assert await _verified(t)


async def test_3a_4_a_chain_that_does_not_verify_is_not_purged(  # type: ignore[no-untyped-def]
    app, seed, superuser, retention_policy: Policy
) -> None:
    retention_policy("audit", days=365)
    t = uuid.uuid4()
    ids = seed(t, [800, 700, 10])
    superuser.execute("UPDATE audit_log SET action = 'forged' WHERE id = %s", (ids[2],))
    result = await _purge(t)
    assert result.status == "not_verified"
    assert [r[0] for r in superuser.execute(CHAIN, (t,)).fetchall()] == ids


async def test_3a_4_entries_younger_than_a_year_are_never_purged(  # type: ignore[no-untyped-def]
    app, seed, superuser, owner_sql, retention_policy: Policy
) -> None:
    """The floor is in the table (CHECK, docs/09 §2.4: at least 12 months online) and in the
    function; with the class disabled (as seeded) nothing goes at all."""
    t = uuid.uuid4()
    ids = seed(t, [800, 364.9, 1])
    assert (await _purge(t)).status == "disabled"
    for days in (364, 30, 0):
        with pytest.raises(psycopg.errors.CheckViolation):
            owner_sql(
                "UPDATE retention_policy SET period_days = %s WHERE data_class = 'audit'", days
            )
    retention_policy("audit", days=365)
    result = await _purge(t)
    assert (result.status, result.count, result.through_id) == ("removed", 1, ids[0])
    assert [r[0] for r in superuser.execute(CHAIN, (t,)).fetchall()][:2] == ids[1:]


async def test_3a_4_the_app_role_cannot_write_an_anchor(  # type: ignore[no-untyped-def]
    app, seed, superuser, retention_policy: Policy
) -> None:
    """Only ``audit_purge()`` writes ``audit.purged`` (a restrictive policy on the app role);
    the old prefix function, which trusted the caller's anchor, is gone."""
    retention_policy("audit", days=365)
    t = uuid.uuid4()
    ids = seed(t, [800, 10])
    async with get_sessionmaker()() as s:
        with pytest.raises(DBAPIError) as raised:
            async with s.begin():
                await scope(s, tenant_id=t)
                await audit.record(
                    s,
                    tenant_id=t,
                    actor=audit.Actor(type="system"),
                    action=audit.PURGE_ACTION,
                    after={"throughId": ids[0], "count": 1, "totalPurged": 1},
                )
        assert getattr(raised.value.orig, "sqlstate", None) == "42501"
        with pytest.raises(DBAPIError) as raised:
            async with s.begin():
                await s.execute(text("SELECT audit_purge_prefix(:t, :x)"), {"t": t, "x": ids[0]})
        assert getattr(raised.value.orig, "sqlstate", None) == "42883"  # undefined_function
        # Any other action is still written as before.
        async with s.begin():
            await scope(s, tenant_id=t)
            await audit.record(
                s, tenant_id=t, actor=audit.Actor(type="system"), action="test.other"
            )
    assert [r[1] for r in superuser.execute(CHAIN, (t,)).fetchall()] == [
        "test.entry",
        "test.entry",
        "test.other",
    ]


FORGED_SPELLINGS = [
    "audit.purged ",
    " audit.purged",
    "AUDIT.PURGED",
    "Audit.Purged",
    "audit.purged\n",
    "audit.purged\t",
    "audit.purged.again",
    "audit. purged",
]


async def test_3a_4_no_spelling_of_the_anchor_gets_past_the_app_role(  # type: ignore[no-untyped-def]
    app, superuser
) -> None:
    """Review item 7: the restrictive policy compared the exact string, and ``'audit.purged '``
    got in. Any action that reads as ``audit.purged`` once case, spaces and other characters
    than letters and dots are set aside is refused; other actions are not."""
    t = uuid.uuid4()
    async with get_sessionmaker()() as s:
        for action in FORGED_SPELLINGS:
            with pytest.raises(DBAPIError) as raised:
                async with s.begin():
                    await scope(s, tenant_id=t)
                    await audit.record(
                        s, tenant_id=t, actor=audit.Actor(type="system"), action=action
                    )
            assert getattr(raised.value.orig, "sqlstate", None) == "42501", repr(action)
        for action in ("audit.purge_requested", "audit.verified", "member.left"):
            async with s.begin():
                await scope(s, tenant_id=t)
                await audit.record(s, tenant_id=t, actor=audit.Actor(type="system"), action=action)
    assert [r[1] for r in superuser.execute(CHAIN, (t,)).fetchall()] == [
        "audit.purge_requested",
        "audit.verified",
        "member.left",
    ]


@pytest.mark.parametrize(
    "at",
    [
        datetime(2026, 12, 24, 10, 11, 12, tzinfo=UTC),  # no fraction
        datetime(2026, 12, 24, 10, 11, 12, 7, tzinfo=UTC),
        datetime(2026, 12, 24, 10, 11, 12, 999999, tzinfo=UTC),
        datetime(2001, 1, 2, 0, 30, 0, 120000, tzinfo=timezone(timedelta(hours=1))),
    ],
)
def test_3a_4_the_database_writes_times_as_python_does(superuser, at: datetime) -> None:  # type: ignore[no-untyped-def]
    """The anchor's times are hashed in SQL: they must be datetime.isoformat() in UTC."""
    got = superuser.execute("SELECT audit_isoformat(%s)", (at,)).fetchone()[0]  # type: ignore[index]
    assert got == at.astimezone(UTC).isoformat()


async def test_3a_4_the_platform_chain_is_purged_too(owner) -> None:  # type: ignore[no-untyped-def]
    """Platform entries (tenant NULL) are shared by every test, so this runs as the superuser
    in a transaction that is rolled back."""
    s = owner
    await s.execute(text("DELETE FROM audit_log WHERE tenant_id IS NULL"))
    await s.execute(
        text(
            "UPDATE retention_policy SET enabled = true, dry_run = false, period_days = 365 "
            "WHERE data_class = 'audit'"
        )
    )
    now = (await s.execute(NOW)).scalar_one()
    prev = None
    for n, age in enumerate([800, 700, 5]):
        at = now - timedelta(days=age)
        digest = audit._row_hash(prev, _record(None, {"n": n}, at))
        await s.execute(
            text(
                "INSERT INTO audit_log (tenant_id, actor_type, action, after, occurred_at, "
                "prev_hash, row_hash) VALUES (NULL, 'system', 'test.entry', CAST(:a AS jsonb), "
                ":at, :p, :h)"
            ),
            {"a": json.dumps({"n": n}), "at": at, "p": prev, "h": digest},
        )
        prev = digest
    assert await audit.verify_chain(s, None)
    result = await audit.purge(s, None, apply=True)
    assert (result.status, result.count) == ("removed", 2)
    assert await audit.verify_chain(s, None)
    await s.execute(text("UPDATE audit_log SET after = '{}' WHERE action = 'test.entry'"))
    assert not await audit.verify_chain(s, None)
