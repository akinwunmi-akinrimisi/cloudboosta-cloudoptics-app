"""Retention purges per data class (ADR-027 §2; UK GDPR Art 5(1)(e); decisions R3-R12).

The period of each class comes from ``retention_policy`` (the database), never from the
caller. The class tests run in one superuser transaction that is rolled back, so ``now()`` is
fixed: a row one microsecond older than ``now() - period`` goes, one exactly at it stays.
Counts are compared with the class's count before the rows were added, so rows other tests
left behind do not matter.
"""

from __future__ import annotations

import logging
import secrets
import uuid
from collections.abc import Callable, Iterator
from datetime import timedelta
from typing import Any

import psycopg
import pytest
from conftest import ADMIN_URL, _with_db

from cloudoptics.platform.settings import Settings, get_settings
from cloudoptics.privacy import retention

Sql = Callable[..., list[tuple[object, ...]]]
Policy = Callable[..., None]
MICRO = timedelta(microseconds=1)


@pytest.fixture
def tx(database: dict[str, str]) -> Iterator[psycopg.Connection]:
    """A superuser connection inside a transaction that is always rolled back."""
    with (
        psycopg.connect(_with_db(ADMIN_URL, database["name"])) as conn,
        conn.transaction(force_rollback=True),
    ):
        yield conn


def _sql(conn: psycopg.Connection, query: str, *params: object) -> list[tuple[Any, ...]]:
    cur = conn.execute(query, params or None)  # type: ignore[arg-type]
    return cur.fetchall() if cur.description else []


def _policy(conn: psycopg.Connection, name: str, days: int) -> Any:
    """Enable the class at ``days`` in this transaction; its cutoff (``now() - days``)."""
    _sql(
        conn,
        "UPDATE retention_policy SET enabled = true, dry_run = false, period_days = %s "
        "WHERE data_class = %s",
        days,
        name,
    )
    return _sql(conn, "SELECT now() - make_interval(days => %s)", days)[0][0]


def _purge(conn: psycopg.Connection, name: str, apply: bool) -> tuple[str, int]:
    row = _sql(conn, "SELECT outcome, affected FROM retention_purge(%s, %s)", name, apply)[0]
    return row[0], row[1]


def _tenant(conn: psycopg.Connection) -> str:
    tenant = str(uuid.uuid4())
    _sql(
        conn,
        "INSERT INTO tenant (id, name, country_code, display_currency) "
        "VALUES (%s, 'Retention Ltd', 'NG', 'NGN')",
        tenant,
    )
    return tenant


def _check(
    conn: psycopg.Connection,
    name: str,
    ids_sql: str,
    key: object,
    seed: Callable[[], tuple[set[Any], set[Any]]],
) -> None:
    """Count before seeding; the dry run counts exactly ``gone`` more; the purge removes
    ``gone`` and keeps ``kept``."""
    _, before = _purge(conn, name, apply=False)
    gone, kept = seed()
    assert gone and kept  # non-vacuous
    present = {r[0] for r in _sql(conn, ids_sql, key)}
    assert gone | kept <= present
    assert _purge(conn, name, apply=False) == ("counted", before + len(gone))
    assert {r[0] for r in _sql(conn, ids_sql, key)} == present
    assert _purge(conn, name, apply=True) == ("removed", before + len(gone))
    left = {r[0] for r in _sql(conn, ids_sql, key)}
    assert left & gone == set()
    assert kept <= left


def test_3a_4_email_log(tx: psycopg.Connection) -> None:
    t = _tenant(tx)
    cut = _policy(tx, "email_log", 90)

    def seed() -> tuple[set[Any], set[Any]]:
        ids = {}
        for label, at in (("old", cut - MICRO), ("edge", cut), ("new", cut + timedelta(days=1))):
            ids[label] = uuid.uuid4()
            _sql(
                tx,
                "INSERT INTO notification (id, tenant_id, kind, dedupe_key, recipients, subject, "
                "status, created_at) VALUES (%s, %s, 'digest', %s, '{}', 'Digest', 'sent', %s)",
                ids[label],
                t,
                secrets.token_hex(4),
                at,
            )
        return {ids["old"]}, {ids["edge"], ids["new"]}

    _check(tx, "email_log", "SELECT id FROM notification WHERE tenant_id = %s", t, seed)


def test_3a_4_invites_end_at_whichever_comes_first(tx: psycopg.Connection) -> None:
    t = _tenant(tx)
    cut = _policy(tx, "invites", 30)
    far = cut + timedelta(days=30)
    cases = {
        # (accepted_at, revoked_at, expires_at)
        "expired": (None, None, cut - MICRO),
        "accepted": (cut - MICRO, None, far),
        "revoked": (None, cut - MICRO, far),
        "expires at the cutoff": (None, None, cut),
        "accepted at the cutoff": (cut, None, far),
        "open": (None, None, far),
    }

    def seed() -> tuple[set[Any], set[Any]]:
        ids = {}
        for label, (accepted, revoked, expires) in cases.items():
            ids[label] = uuid.uuid4()
            _sql(
                tx,
                "INSERT INTO invite (id, tenant_id, email, role, expires_at, accepted_at, "
                "revoked_at) VALUES (%s, %s, %s, 'viewer', %s, %s, %s)",
                ids[label],
                t,
                f"guest-{secrets.token_hex(3)}@example.com",
                expires,
                accepted,
                revoked,
            )
        return (
            {ids["expired"], ids["accepted"], ids["revoked"]},
            {ids["expires at the cutoff"], ids["accepted at the cutoff"], ids["open"]},
        )

    _check(tx, "invites", "SELECT id FROM invite WHERE tenant_id = %s", t, seed)


def test_3a_4_connect_invites(tx: psycopg.Connection) -> None:
    t = _tenant(tx)
    cut = _policy(tx, "connect_invites", 30)
    far = cut + timedelta(days=30)
    cases = {
        "expired": (None, None, cut - MICRO),
        "connected": (cut - MICRO, None, far),
        "revoked": (None, cut - MICRO, far),
        "edge": (None, cut, far),
        "open": (None, None, far),
    }

    def seed() -> tuple[set[Any], set[Any]]:
        ids = {}
        for label, (connected, revoked, expires) in cases.items():
            ids[label] = uuid.uuid4()
            _sql(
                tx,
                "INSERT INTO connect_invite (id, tenant_id, provider, email, token_hash, "
                "expires_at, connected_at, revoked_at) VALUES (%s, %s, 'aws', "
                "'admin@example.com', %s, %s, %s, %s)",
                ids[label],
                t,
                secrets.token_bytes(32),
                expires,
                connected,
                revoked,
            )
        return {ids["expired"], ids["connected"], ids["revoked"]}, {ids["edge"], ids["open"]}

    _check(tx, "connect_invites", "SELECT id FROM connect_invite WHERE tenant_id = %s", t, seed)


def test_3a_4_sign_up_sources_become_totals(tx: psycopg.Connection) -> None:
    """R12: the step is kept (the funnel counts it, once); who and which campaign go."""
    t = _tenant(tx)
    cut = _policy(tx, "signups", 396)
    _, before = _purge(tx, "signups", apply=False)
    rows = {
        "old": (cut - MICRO, "ads", "workspace_created"),
        "edge": (cut, "ads", "connect_started"),
        "new": (cut + timedelta(days=1), "ads", "connected"),
        "already totals": (cut - timedelta(days=1), None, "first_costs"),
    }
    ids = {}
    for label, (at, source, event) in rows.items():
        ids[label] = _sql(
            tx,
            "INSERT INTO funnel_event (event, tenant_id, occurred_at, source, campaign, "
            "landing_path) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
            event,
            t,
            at,
            source,
            source and "spring",
            source and "/pricing",
        )[0][0]
    assert _purge(tx, "signups", apply=False) == ("counted", before + 1)
    assert _purge(tx, "signups", apply=True) == ("removed", before + 1)
    after = {
        r[0]: r[1:]
        for r in _sql(
            tx,
            "SELECT id, source, campaign, landing_path, user_id, event FROM funnel_event "
            "WHERE tenant_id = %s",
            t,
        )
    }
    assert set(after) == set(ids.values())
    assert after[ids["old"]] == (None, None, None, None, "workspace_created")
    assert after[ids["edge"]][:3] == ("ads", "spring", "/pricing")
    assert after[ids["new"]][:3] == ("ads", "spring", "/pricing")
    assert _purge(tx, "signups", apply=False) == ("counted", 0)  # once anonymised, not again


def test_3a_4_site_visits(tx: psycopg.Connection) -> None:
    cut = _policy(tx, "site_visits", 400)
    path = f"/retention-test-{secrets.token_hex(3)}"

    def seed() -> tuple[set[Any], set[Any]]:
        ids = {}
        for label, at in (("old", cut - MICRO), ("edge", cut), ("new", cut + timedelta(days=1))):
            ids[label] = _sql(
                tx,
                "INSERT INTO site_event (occurred_at, kind, path) VALUES (%s, 'page_view', %s) "
                "RETURNING id",
                at,
                path,
            )[0][0]
        return {ids["old"]}, {ids["edge"], ids["new"]}

    _check(tx, "site_visits", "SELECT id FROM site_event WHERE path = %s", path, seed)


def test_3a_4_exports(tx: psycopg.Connection) -> None:
    t = _tenant(tx)
    user = uuid.uuid4()
    _sql(
        tx,
        "INSERT INTO app_user (id, email, auth_subject) VALUES (%s, %s, %s)",
        user,
        f"exporter-{secrets.token_hex(3)}@example.com",
        f"dev|{user}",
    )
    cut = _policy(tx, "exports", 7)

    def seed() -> tuple[set[Any], set[Any]]:
        ids = {}
        for label, at in (("old", cut - MICRO), ("edge", cut), ("new", cut + timedelta(days=1))):
            ids[label] = uuid.uuid4()
            _sql(
                tx,
                "INSERT INTO export_job (id, tenant_id, requested_by, kind, file_name, "
                "created_at, expires_at) VALUES (%s, %s, %s, 'costs', 'costs.csv', %s, "
                "now() + interval '1 day')",
                ids[label],
                t,
                user,
                at,
            )
        return {ids["old"]}, {ids["edge"], ids["new"]}

    _check(tx, "exports", "SELECT id FROM export_job WHERE tenant_id = %s", t, seed)


def test_3a_4_metrics_by_utc_day(tx: psycopg.Connection) -> None:
    t = _tenant(tx)
    cut = _policy(tx, "metrics", 40)
    day = _sql(tx, "SELECT (%s::timestamptz AT TIME ZONE 'UTC')::date", cut)[0][0]
    conn, resource = str(uuid.uuid4()), str(uuid.uuid4())
    _sql(
        tx,
        "INSERT INTO cloud_connection (id, tenant_id, provider_account_id, account_type, "
        "role_arn, external_id_enc, stack_name) VALUES (%s, %s, '123456789012', 'standalone', "
        "'arn', '\\x02', 's')",
        conn,
        t,
    )
    _sql(
        tx,
        "INSERT INTO resource (id, tenant_id, connection_id, provider_account_id, region_id, "
        "resource_type, resource_id) VALUES (%s, %s, %s, '123456789012', 'eu-west-1', "
        "'ebs_volume', 'vol-1')",
        resource,
        t,
        conn,
    )
    days = [day - timedelta(days=1), day, day + timedelta(days=1)]

    def seed() -> tuple[set[Any], set[Any]]:
        for d in days:
            _sql(
                tx,
                "INSERT INTO resource_metric (tenant_id, resource_id, metric, day, hourly) "
                "VALUES (%s, %s, 'cpu', %s, array_fill(0::real, ARRAY[24]))",
                t,
                resource,
                d,
            )
        return {days[0]}, {days[1], days[2]}

    _check(tx, "metrics", "SELECT day FROM resource_metric WHERE tenant_id = %s", t, seed)


def test_3a_4_idle_accounts_at_the_cutoff(tx: psycopg.Connection) -> None:
    cut = _policy(tx, "accounts", 30)
    ids = {}
    for label, seen in (("old", cut - MICRO), ("edge", cut)):
        ids[label] = uuid.uuid4()
        _sql(
            tx,
            "INSERT INTO app_user (id, email, auth_subject, last_seen_at) VALUES (%s, %s, %s, %s)",
            ids[label],
            f"idle-{secrets.token_hex(3)}@example.com",
            f"dev|{ids[label]}",
            seen,
        )
    listed = {r[0] for r in _sql(tx, "SELECT id FROM retention_account_candidates('{}', 100000)")}
    assert ids["old"] in listed and ids["edge"] not in listed


def _tombstone(
    conn: psycopg.Connection, marker: str, deleted_days: int, confirmed: object
) -> uuid.UUID:
    """An erased account whose sign-in deletion was confirmed at ``confirmed`` (None: still
    pending at the provider)."""
    user = uuid.uuid4()
    _sql(
        conn,
        "INSERT INTO app_user (id, email, auth_subject, deleted_at, deleted_subject_hash, "
        "sign_in_deleted_at) VALUES (%s, %s, %s, now() - make_interval(days => %s), %s, %s)",
        user,
        f"deleted+{user}-{marker}@deleted.invalid",
        f"deleted|{user}",
        deleted_days,
        secrets.token_bytes(32),
        confirmed,
    )
    return user


def test_3a_4_sign_in_hashes_go_once_the_deletion_was_confirmed_long_enough_ago(
    tx: psycopg.Connection,
) -> None:
    """Review item 3 (UK GDPR Art 5(1)(e), Recital 26): the hash of an erased person's sign-in
    ID is a pseudonym. It goes once the provider confirmed the sign-in's deletion more than
    the period ago; it stays while the deletion is pending, however old the erasure."""
    marker = secrets.token_hex(4)
    cut = _policy(tx, "sign_in_hashes", 30)

    def seed() -> tuple[set[Any], set[Any]]:
        gone = {_tombstone(tx, marker, 40, cut - MICRO)}
        kept = {
            _tombstone(tx, marker, 40, cut),  # exactly at the cutoff
            _tombstone(tx, marker, 400, None),  # still pending at the provider
            _tombstone(tx, marker, 2, cut + timedelta(days=29)),
        }
        return gone, kept

    _check(
        tx,
        "sign_in_hashes",
        "SELECT id FROM app_user WHERE deleted_subject_hash IS NOT NULL AND email LIKE %s",
        f"%-{marker}@deleted.invalid",
        seed,
    )
    # The tombstone itself stays: only the hash goes.
    rows = _sql(
        tx,
        "SELECT deleted_at IS NOT NULL, auth_subject LIKE 'deleted|%%' FROM app_user "
        "WHERE email LIKE %s",
        f"%-{marker}@deleted.invalid",
    )
    assert rows == [(True, True)] * 4


def test_3a_4_the_hash_stays_until_the_sign_in_deletion_is_confirmed(
    tx: psycopg.Connection,
) -> None:
    """The table's own check (review item 3): a pending tombstone keeps its hash, the hash and
    the confirmation are only ever on a tombstone."""
    pending = _tombstone(tx, "check", 10, None)
    confirmed = _tombstone(tx, "check", 10, datetime_now(tx))
    live = uuid.uuid4()
    _sql(
        tx,
        "INSERT INTO app_user (id, email, auth_subject) VALUES (%s, %s, %s)",
        live,
        f"live-{secrets.token_hex(3)}@example.com",
        f"dev|{live}",
    )
    refused = (
        ("UPDATE app_user SET deleted_subject_hash = NULL WHERE id = %s", pending),
        ("UPDATE app_user SET sign_in_deleted_at = now() WHERE id = %s", live),
        ("UPDATE app_user SET deleted_subject_hash = %s WHERE id = %s", b"h" * 32, live),
    )
    for query, *params in refused:
        with pytest.raises(psycopg.errors.CheckViolation), tx.transaction():
            _sql(tx, query, *params)
    _sql(tx, "UPDATE app_user SET deleted_subject_hash = NULL WHERE id = %s", confirmed)


def datetime_now(conn: psycopg.Connection) -> Any:
    return _sql(conn, "SELECT now()")[0][0]


def test_3a_4_the_audit_purge_refuses_under_a_year_without_the_tables_check(
    tx: psycopg.Connection,
) -> None:
    """Defence in depth: even if the table's floor were dropped, audit_purge() itself refuses a
    period under 365 days (docs/09 §2.4)."""
    _sql(tx, "ALTER TABLE retention_policy DROP CONSTRAINT retention_policy_floor")
    _sql(
        tx,
        "UPDATE retention_policy SET enabled = true, dry_run = false, period_days = 364 "
        "WHERE data_class = 'audit'",
    )
    with pytest.raises(psycopg.errors.InvalidParameterValue), tx.transaction():
        _sql(tx, "SELECT * FROM audit_purge(NULL, true)")
    _sql(tx, "UPDATE retention_policy SET period_days = 365 WHERE data_class = 'audit'")
    assert _sql(tx, "SELECT outcome FROM audit_purge(NULL, false)")[0][0] in ("nothing", "counted")


def test_3a_4_a_disabled_class_lists_nothing(tx: psycopg.Connection) -> None:
    """While a class is off, the database lists no idle account and no audit chain at all, so
    the job never even reads ids for it."""
    t = _tenant(tx)
    idle = uuid.uuid4()
    _sql(
        tx,
        "INSERT INTO app_user (id, email, auth_subject, last_seen_at) "
        "VALUES (%s, %s, %s, now() - interval '1000 days')",
        idle,
        f"idle-{secrets.token_hex(3)}@example.com",
        f"dev|{idle}",
    )
    _sql(
        tx,
        "INSERT INTO audit_log (tenant_id, actor_type, action, occurred_at, row_hash) "
        "VALUES (%s, 'system', 'test.entry', now() - interval '1000 days', sha256('x'))",
        t,
    )
    accounts = "SELECT id FROM retention_account_candidates('{}', 100000)"
    chains = "SELECT tenant_id FROM audit_retention_chains()"
    _sql(
        tx, "UPDATE retention_policy SET enabled = false WHERE data_class IN ('accounts', 'audit')"
    )
    assert _sql(tx, accounts) == [] and _sql(tx, chains) == []
    # Non-vacuous: switched on, both are listed.
    _sql(tx, "UPDATE retention_policy SET enabled = true WHERE data_class IN ('accounts', 'audit')")
    assert (idle,) in _sql(tx, accounts)
    assert (uuid.UUID(t),) in _sql(tx, chains)


def test_3a_4_the_tables_dry_run_wins_over_the_caller(tx: psycopg.Connection) -> None:
    """The database's own check, not only the job's: while a class is in dry run, a caller
    asking to apply only counts, and an idle account is not erased."""
    t = _tenant(tx)
    cut = _policy(tx, "email_log", 90)
    _policy(tx, "accounts", 30)
    note, idle = uuid.uuid4(), uuid.uuid4()
    _sql(
        tx,
        "INSERT INTO notification (id, tenant_id, kind, dedupe_key, recipients, subject, "
        "status, created_at) VALUES (%s, %s, 'digest', %s, '{}', 'Digest', 'sent', %s)",
        note,
        t,
        secrets.token_hex(4),
        cut - timedelta(days=1),
    )
    _sql(
        tx,
        "INSERT INTO app_user (id, email, auth_subject, last_seen_at) "
        "VALUES (%s, %s, %s, now() - interval '31 days')",
        idle,
        f"idle-{secrets.token_hex(3)}@example.com",
        f"dev|{idle}",
    )
    erase = "SELECT retention_erase_account(%s, '{}', %s)"
    _sql(
        tx,
        "UPDATE retention_policy SET dry_run = true WHERE data_class IN ('email_log', 'accounts')",
    )
    outcome, counted = _purge(tx, "email_log", apply=True)
    assert outcome == "counted" and counted >= 1
    assert _sql(tx, "SELECT 1 FROM notification WHERE id = %s", note) == [(1,)]
    assert _sql(tx, erase, idle, b"h" * 32) == [(None,)]
    assert _sql(tx, "SELECT deleted_at FROM app_user WHERE id = %s", idle) == [(None,)]
    # Non-vacuous: out of dry run, the same calls remove and erase.
    _sql(
        tx,
        "UPDATE retention_policy SET dry_run = false WHERE data_class IN ('email_log', 'accounts')",
    )
    assert _purge(tx, "email_log", apply=True)[0] == "removed"
    assert _sql(tx, "SELECT 1 FROM notification WHERE id = %s", note) == []
    assert _sql(tx, erase, idle, b"h" * 32)[0][0] is not None


def test_3a_4_the_database_refuses_unknown_classes_and_takes_no_period(
    tx: psycopg.Connection,
) -> None:
    for name in ("passwords", "audit", "accounts"):
        with pytest.raises(psycopg.errors.InvalidParameterValue), tx.transaction():
            _purge(tx, name, apply=False)
    # The old signature, with a caller's cutoff, is gone.
    with pytest.raises(psycopg.errors.UndefinedFunction), tx.transaction():
        _sql(tx, "SELECT retention_purge('email_log', now() - interval '25 hours', true)")


# Floors and ceilings per class (ADR-027 §2): the table refuses anything outside them.
BOUNDS = {
    "audit": (365, None),
    "accounts": (30, None),
    "sign_in_hashes": (7, None),  # re-verify of b483961, nit 2
    "email_log": (30, None),
    "invites": (7, None),
    "connect_invites": (7, None),
    "signups": (30, None),
    "site_visits": (30, 400),
    "exports": (1, 7),
    "metrics": (32, 40),
}


@pytest.mark.parametrize(("name", "bounds"), sorted(BOUNDS.items()))
def test_3a_4_each_class_has_a_floor(
    tx: psycopg.Connection, name: str, bounds: tuple[int, int | None]
) -> None:
    floor, ceiling = bounds
    update = "UPDATE retention_policy SET period_days = %s WHERE data_class = %s"
    with tx.transaction():
        _sql(tx, update, floor, name)
    with pytest.raises(psycopg.errors.CheckViolation), tx.transaction():
        _sql(tx, update, floor - 1, name)
    if ceiling is not None:
        with tx.transaction():
            _sql(tx, update, ceiling, name)
        with pytest.raises(psycopg.errors.CheckViolation), tx.transaction():
            _sql(tx, update, ceiling + 1, name)


def test_3a_4_seeded_disabled_and_in_dry_run(tx: psycopg.Connection) -> None:
    rows = _sql(
        tx, "SELECT data_class, decision, enabled, period_days, dry_run FROM retention_policy"
    )
    assert sorted(r[0] for r in rows) == sorted(retention.CLASSES) == sorted(BOUNDS)
    assert {r[0]: (r[2], r[4]) for r in rows} == {c: (False, True) for c in BOUNDS}
    assert {r[0]: r[1] for r in rows} == {
        "audit": "R4",
        "accounts": "R5",
        "sign_in_hashes": "R5",
        "email_log": "R8",
        "invites": "R11",
        "connect_invites": "R11",
        "signups": "R12",
        "site_visits": "R6",
        "exports": "R3",
        "metrics": "R3",
    }


@pytest.fixture
def settings() -> Any:
    s = get_settings()
    saved = s.model_dump()
    yield s
    for k, v in saved.items():
        setattr(s, k, v)


def _old_notification(owner_sql: Sql, days: int = 100) -> uuid.UUID:
    tenant = str(uuid.uuid4())
    owner_sql(
        "INSERT INTO tenant (id, name, country_code, display_currency) "
        "VALUES (%s, 'Retention Ltd', 'NG', 'NGN')",
        tenant,
    )
    old = uuid.uuid4()
    owner_sql(
        "INSERT INTO notification (id, tenant_id, kind, dedupe_key, recipients, subject, status, "
        "created_at) VALUES (%s, %s, 'digest', 'k', '{customer@example.com}', 'Secret subject', "
        "'sent', now() - make_interval(days => %s))",
        old,
        tenant,
        days,
    )
    return old


async def test_3a_4_off_by_default_and_dry_run_by_default(app) -> None:  # type: ignore[no-untyped-def]
    fresh = Settings()
    assert fresh.retention_purge_enabled is False
    assert fresh.retention_purge_dry_run is True
    assert await retention.run(settings=fresh) == []


async def test_3a_4_a_purge_needs_both_switches(  # type: ignore[no-untyped-def]
    app, owner_sql: Sql, settings, retention_policy: Policy
) -> None:
    old = _old_notification(owner_sql)
    settings.retention_purge_dry_run = False
    # The class on in the table, the setting off: nothing runs.
    retention_policy("email_log", days=90)
    assert await retention.run(settings=settings) == []
    assert owner_sql("SELECT 1 FROM notification WHERE id = %s", old)
    # The setting on, the class off in the table: nothing either.
    settings.retention_purge_enabled = True
    retention_policy("email_log", enabled=False)
    outcomes = {o.name: o for o in await retention.run(settings=settings)}
    assert outcomes["email_log"].status == "disabled" and outcomes["email_log"].count == 0
    assert owner_sql("SELECT 1 FROM notification WHERE id = %s", old)
    # The table's own dry run only counts, whatever the setting.
    retention_policy("email_log", days=90, dry_run=True)
    # Idle accounts too: the job lists them and erases none (it asks no erasure at all).
    idle = uuid.uuid4()
    owner_sql(
        "INSERT INTO app_user (id, email, auth_subject, last_seen_at) "
        "VALUES (%s, %s, %s, now() - interval '400 days')",
        idle,
        f"idle-{secrets.token_hex(3)}@example.com",
        f"dev|{idle}",
    )
    retention_policy("accounts", days=30, dry_run=True)
    try:
        outcomes = {o.name: o for o in await retention.run(settings=settings)}
        assert outcomes["email_log"].status == "counted" and outcomes["email_log"].count >= 1
        assert owner_sql("SELECT 1 FROM notification WHERE id = %s", old)
        assert outcomes["accounts"].status == "counted" and outcomes["accounts"].count >= 1
        gone = owner_sql("SELECT deleted_at IS NOT NULL FROM app_user WHERE id = %s", idle)
        assert gone == [(False,)]
    finally:
        owner_sql("DELETE FROM app_user WHERE id = %s", idle)


async def test_3a_4_run_counts_then_removes_and_logs_ids_only(  # type: ignore[no-untyped-def]
    app, owner_sql: Sql, settings, caplog, retention_policy: Policy
) -> None:
    old = _old_notification(owner_sql)
    settings.retention_purge_enabled = True
    retention_policy("email_log", days=90)

    caplog.set_level(logging.INFO, logger="cloudoptics.privacy.retention")
    outcomes = {o.name: o for o in await retention.run(settings=settings)}
    email = outcomes["email_log"]
    assert (email.decision, email.days, email.dry_run) == ("R8", 90, True)
    assert email.cutoff is not None and email.count >= 1
    assert owner_sql("SELECT 1 FROM notification WHERE id = %s", old)
    assert outcomes["audit"].status == "disabled" and outcomes["audit"].count == 0
    assert set(outcomes) == set(retention.CLASSES)

    settings.retention_purge_dry_run = False
    outcomes = {o.name: o for o in await retention.run(settings=settings)}
    assert outcomes["email_log"].status == "removed" and outcomes["email_log"].count >= 1
    assert owner_sql("SELECT 1 FROM notification WHERE id = %s", old) == []
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "retention email_log (R8): removed days=90" in logged
    assert "customer@example.com" not in logged and "Secret subject" not in logged


async def test_3a_4_one_class_failing_does_not_stop_the_others(  # type: ignore[no-untyped-def]
    app, owner_sql: Sql, settings, caplog, retention_policy: Policy, monkeypatch
) -> None:
    """N6: each class runs on its own; a failure logs the exception type only."""
    old = _old_notification(owner_sql)
    settings.retention_purge_enabled = True
    settings.retention_purge_dry_run = False
    retention_policy("audit", days=365)
    retention_policy("email_log", days=90)

    async def broken(*args: object) -> retention.Outcome:
        raise RuntimeError("customer@example.com secret detail")

    monkeypatch.setattr(retention, "_audit", broken)
    caplog.set_level(logging.INFO, logger="cloudoptics.privacy.retention")
    outcomes = {o.name: o for o in await retention.run(settings=settings)}

    assert outcomes["audit"].status == "failed"
    assert outcomes["email_log"].status == "removed"
    assert owner_sql("SELECT 1 FROM notification WHERE id = %s", old) == []
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "retention audit (R4): failed: RuntimeError" in logged
    assert "customer@example.com" not in logged and "secret detail" not in logged
    assert all(not r.exc_info for r in caplog.records)
