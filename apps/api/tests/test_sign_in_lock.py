"""Sign-in takes no row lock for an unchanged user (migration 0081, ADR-029 §2a).

Every signed-in request calls ``app_user_sign_in()``. Before 0081 its ``ON CONFLICT DO UPDATE``
locked the user's row on every call until the request's transaction ended, so one person's
parallel requests ran one at a time, each holding a pooled connection while it waited, and
other workspaces queued behind them (review of PR #203, reproduced here).
"""

from __future__ import annotations

import asyncio
import secrets
import time
import uuid
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from conftest import ADMIN_URL, API_DIR, _with_db
from psycopg import errors, sql
from test_deploy_review_migration import OWN_ALL

from cloudoptics.identity import routes as identity_routes
from cloudoptics.platform import db

HANDLER_S = 0.4  # stands in for a request's own SQL time, inside its transaction
# 0079 (ADR-027 §4) adds the subject's keyed hash and the token's iat and auth_time, which only
# an erased account's tombstone is checked against: no hash here, so nothing is refused.
SIGN_IN = (
    "SELECT id, email, display_name, outcome, released, created "
    "FROM app_user_sign_in(%s, %s, %s, %s, %s, NULL, NULL, NULL)"
)
LOCK_WAITERS = (
    "SELECT count(*) FROM pg_stat_activity WHERE usename = 'cloudoptics_app' "
    "AND wait_event_type = 'Lock'"
)


def _plain(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://", 1)


# --- The function itself --------------------------------------------------------------------


def test_3a_3_an_unchanged_sign_in_locks_nothing_and_a_changed_one_still_updates(
    database: dict[str, str],
) -> None:
    sub = f"dev|{secrets.token_hex(6)}"
    email = f"lock-{secrets.token_hex(4)}@example.com"
    app_url, owner_url = _plain(database["app"]), _plain(database["owner"])
    with psycopg.connect(app_url, autocommit=True) as first:
        created = first.execute(SIGN_IN, (uuid.uuid4(), sub, email, "Ada", True)).fetchone()
    assert created is not None and created[3:] == ("ok", None, True)
    user_id = created[0]

    with psycopg.connect(app_url) as request, psycopg.connect(owner_url, autocommit=True) as other:
        pid = request.info.backend_pid
        # The same details again (no name in the token keeps the stored one): no write.
        for name in ("Ada", None):
            row = request.execute(SIGN_IN, (uuid.uuid4(), sub, email, name, True)).fetchone()
            assert row == (user_id, email, "Ada", "ok", None, False)
            # A transaction that wrote or locked a row has a transaction ID (pg_locks).
            held = other.execute(
                "SELECT count(*) FROM pg_locks WHERE pid = %s AND locktype = 'transactionid'",
                (pid,),
            ).fetchone()
            assert held == (0,)
            other.execute(
                "SELECT 1 FROM app_user WHERE id = %s FOR UPDATE NOWAIT", (user_id,)
            ).fetchall()
        request.rollback()

        # Anything that changed takes 0041's path: the row is updated (and locked).
        for changed in (
            (email.upper(), "Ada", True),  # same email, other case: stored as given, as before
            (email, "Ada Lovelace", True),
            (email, "Ada", False),
        ):
            row = request.execute(SIGN_IN, (uuid.uuid4(), sub, *changed)).fetchone()
            assert row is not None and row[0] == user_id and row[1] == changed[0]
            assert row[2] == changed[1] and row[3:] == ("ok", None, False)
            with pytest.raises(errors.LockNotAvailable):
                other.execute("SELECT 1 FROM app_user WHERE id = %s FOR UPDATE NOWAIT", (user_id,))
            request.rollback()


def test_3a_3_the_unchanged_path_keeps_the_email_collision_policy(database: dict[str, str]) -> None:
    """A sign-in whose email another subject holds still goes through the policy."""
    app_url = _plain(database["app"])
    email = f"held-{secrets.token_hex(4)}@example.com"
    with psycopg.connect(app_url, autocommit=True) as conn:
        holder = conn.execute(SIGN_IN, (uuid.uuid4(), "dev|holder-" + email, email, None, True))
        assert holder.fetchone() is not None
        refused = conn.execute(
            SIGN_IN, (uuid.uuid4(), "dev|other-" + email, email, None, True)
        ).fetchone()
        assert refused is not None and refused[3] == "email_in_use"


# 0079 writes last_seen_at once a day (ADR-027 §3). Every request of a page-load wave reads the
# same day-old value; review of PR #200 (0f555be): when each of them wrote it, the first one's
# row lock queued the rest, the pre-0081 queue again, at each person's first page load of the day.
WROTE = "SELECT count(*) FROM pg_locks WHERE pid = %s AND locktype = 'transactionid'"
# What a foreign key check runs on the referenced row (PostgreSQL 16 ri_triggers.c,
# RI_FKey_check: "SELECT 1 FROM [ONLY] <pktable> x WHERE pkatt1 = $1 [AND ...] FOR KEY SHARE OF
# x"): it conflicts with FOR UPDATE only (PostgreSQL 16, explicit locking, Table 13.3).
FK_CHECK = "SELECT 1 FROM ONLY public.app_user x WHERE x.id = %s FOR KEY SHARE OF x"


def _day_old_user(app_url: str, owner_url: str) -> tuple[uuid.UUID, str, str]:
    sub = f"dev|{secrets.token_hex(6)}"
    email = f"day-{secrets.token_hex(4)}@example.com"
    with psycopg.connect(app_url, autocommit=True) as conn:
        created = conn.execute(SIGN_IN, (uuid.uuid4(), sub, email, "Ada", True)).fetchone()
    assert created is not None and created[5] is True
    with psycopg.connect(owner_url, autocommit=True) as owner:
        owner.execute(
            "UPDATE app_user SET last_seen_at = now() - interval '2 days' WHERE id = %s",
            (created[0],),
        )
    return created[0], sub, email


def _last_seen(owner: psycopg.Connection, user_id: uuid.UUID) -> tuple[bool, int]:
    """(seen in the last minute, the 32-bit ID of the transaction that last wrote the row)."""
    row = owner.execute(
        "SELECT last_seen_at > now() - interval '1 minute', xmin::text::bigint "
        "FROM app_user WHERE id = %s",
        (user_id,),
    ).fetchone()
    assert row is not None
    return bool(row[0]), int(row[1])


def test_3a_3_the_first_wave_of_the_day_writes_last_seen_at_once_and_waits_on_nothing(
    database: dict[str, str],
) -> None:
    """The reviewer's probe: a user last seen two days ago; request 1 signs in and its
    transaction stays open (the handler runs); request 2 of the same wave, with a 1 s lock
    timeout, must not wait. Only request 1 writes, and nothing it holds blocks a foreign key
    check on the user (another request inserting a row that refers to them)."""
    app_url, owner_url = _plain(database["app"]), _plain(database["owner"])
    user_id, sub, email = _day_old_user(app_url, owner_url)
    expected = (user_id, email, "Ada", "ok", None, False)
    with (
        psycopg.connect(app_url) as first,
        psycopg.connect(app_url) as second,
        psycopg.connect(owner_url) as other,
        psycopg.connect(owner_url, autocommit=True) as owner,
    ):
        assert first.execute(SIGN_IN, (uuid.uuid4(), sub, email, "Ada", True)).fetchone() == (
            expected
        )
        row = first.execute("SELECT pg_current_xact_id_if_assigned()::text::bigint").fetchone()
        assert row is not None and row[0] is not None  # request 1 wrote last_seen_at
        writer = int(row[0]) % 2**32

        second.execute("SET lock_timeout = '1s'")
        assert second.execute(SIGN_IN, (uuid.uuid4(), sub, email, None, True)).fetchone() == (
            expected
        )
        assert owner.execute(WROTE, (second.info.backend_pid,)).fetchone() == (0,)

        other.execute("SET lock_timeout = '1s'")
        assert other.execute(FK_CHECK, (user_id,)).fetchone() == (1,)
        other.rollback()

        first.commit()
        second.rollback()
        assert _last_seen(owner, user_id) == (True, writer)

        # The rest of the day: read only, no write, no lock.
        third = second.execute(SIGN_IN, (uuid.uuid4(), sub, email, "Ada", True)).fetchone()
        assert third == expected
        assert owner.execute(WROTE, (second.info.backend_pid,)).fetchone() == (0,)
        second.rollback()
        assert _last_seen(owner, user_id) == (True, writer)


def test_3a_3_a_changed_sign_in_on_a_day_old_user_still_updates_and_waits(
    database: dict[str, str],
) -> None:
    """A sign-in whose details changed is not skipped: it takes 0041's path, waits for the
    row like 0081, and writes the change and last_seen_at."""
    app_url, owner_url = _plain(database["app"]), _plain(database["owner"])
    user_id, sub, email = _day_old_user(app_url, owner_url)
    with (
        psycopg.connect(app_url) as first,
        psycopg.connect(app_url) as second,
        psycopg.connect(owner_url, autocommit=True) as owner,
    ):
        assert first.execute(SIGN_IN, (uuid.uuid4(), sub, email, "Ada", True)).fetchone()
        second.execute("SET lock_timeout = '1s'")
        with pytest.raises(errors.LockNotAvailable):
            second.execute(SIGN_IN, (uuid.uuid4(), sub, email, "Ada Lovelace", True))
        second.rollback()
        first.rollback()  # request 1 ends without its write: last_seen_at is still day-old
        assert _last_seen(owner, user_id)[0] is False

        changed = second.execute(SIGN_IN, (uuid.uuid4(), sub, email, "Ada Lovelace", True))
        assert changed.fetchone() == (user_id, email, "Ada Lovelace", "ok", None, False)
        second.commit()
        assert _last_seen(owner, user_id)[0] is True


# --- Through the API: one person's wave no longer queues everyone ---------------------------


async def test_3a_3_one_users_parallel_requests_no_longer_wait_on_each_other_or_others(
    client: Any, login: Any, database: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's experiment: six requests from one user at once, and another user's
    request 50 ms later, on the API's pool of 3. Before 0081 the six ran one after another
    (each waiting on the row lock while holding a connection), so the wave took six handler
    times and the other user waited behind it."""
    assert db.pool_settings("main")["pool_size"] == 3
    a = await login()
    b = await login()
    others = [await login() for _ in range(6)]
    for headers in (a, b, *others):  # users exist, the pool is open
        assert (await client.get("/v1/me", headers=headers)).status_code == 200
    # The wave is the person's first of the day (0079 writes last_seen_at once a day; review
    # of PR #200): every request reads the day-old value, one writes it, none waits.
    a_id = (await client.get("/v1/me", headers=a)).json()["id"]
    with psycopg.connect(_plain(database["owner"]), autocommit=True) as owner:
        owner.execute(
            "UPDATE app_user SET last_seen_at = now() - interval '2 days' WHERE id = %s", (a_id,)
        )

    real = identity_routes._me

    async def slow(user: Any, session: Any) -> Any:
        await asyncio.sleep(HANDLER_S)
        return await real(user, session)

    monkeypatch.setattr(identity_routes, "_me", slow)

    started = time.monotonic()
    rs = await asyncio.gather(*(client.get("/v1/me", headers=h) for h in others))
    six_users = time.monotonic() - started
    assert {r.status_code for r in rs} == {200}

    peak = 0
    stop = asyncio.Event()

    async def watch() -> None:
        nonlocal peak
        async with await psycopg.AsyncConnection.connect(
            _plain(database["owner"]), autocommit=True
        ) as conn:
            while not stop.is_set():
                row = await (await conn.execute(LOCK_WAITERS)).fetchone()
                peak = max(peak, int(row[0]) if row else 0)
                await asyncio.sleep(0.02)

    async def other_user() -> float:
        await asyncio.sleep(0.05)
        begun = time.monotonic()
        assert (await client.get("/v1/me", headers=b)).status_code == 200
        return time.monotonic() - begun

    watcher = asyncio.create_task(watch())
    started = time.monotonic()
    b_latency, wave = await asyncio.gather(
        other_user(), asyncio.gather(*(client.get("/v1/me", headers=a) for _ in range(6)))
    )
    one_user = time.monotonic() - started
    stop.set()
    await watcher
    assert {r.status_code for r in wave} == {200}

    assert peak == 0, f"{peak} requests waited on a row lock"
    with psycopg.connect(_plain(database["owner"]), autocommit=True) as owner:
        seen = owner.execute(
            "SELECT last_seen_at > now() - interval '1 minute' FROM app_user WHERE id = %s",
            (a_id,),
        ).fetchone()
    assert seen == (True,)
    # Six requests from one person now take what six people's take (two rounds of the pool),
    # not six handler times one after another.
    assert one_user < 6 * HANDLER_S, (one_user, six_users)
    assert one_user < 2 * six_users, (one_user, six_users)
    # The other user waits for a free connection only (at most the wave's two rounds).
    assert b_latency < 2 * six_users, (b_latency, six_users)


# --- 0081 round trip as the managed cluster's owner -----------------------------------------


def _function(conn: psycopg.Connection) -> tuple[object, ...]:
    row = conn.execute(
        "SELECT p.prosecdef, p.proconfig, pg_get_userbyid(p.proowner), "
        "has_function_privilege('cloudoptics_app', p.oid, 'EXECUTE'), "
        "has_function_privilege('public', p.oid, 'EXECUTE'), p.prosrc, "
        "(SELECT version_num FROM alembic_version), "
        "(SELECT tableowner FROM pg_tables WHERE tablename = 'app_user') "
        "FROM pg_proc p WHERE p.oid = to_regprocedure("
        "'app_user_sign_in(uuid, text, text, text, boolean)')"
    ).fetchone()
    assert row is not None
    return tuple(row)


def test_3a_3_0081_round_trip_as_a_plain_owner() -> None:
    """0081 replaces the function and its downgrade puts 0041's back, both run by an owner with
    no superuser and no BYPASSRLS (as doadmin on the managed cluster); the function keeps
    SECURITY DEFINER, its search_path, the table owner as owner and EXECUTE for the app role
    only."""
    try:
        admin = psycopg.connect(ADMIN_URL, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL not available: {exc}")
    name = f"cloudoptics_mig_{secrets.token_hex(4)}"
    owner = f"mig_owner_{secrets.token_hex(4)}"
    password = secrets.token_hex(12)
    admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    admin.execute(
        sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD {}").format(
            sql.Identifier(owner), sql.Literal(password)
        )
    )
    try:
        cfg = Config(str(API_DIR / "alembic.ini"))
        url = _with_db(ADMIN_URL, name).replace("postgresql://", "postgresql+psycopg://")
        cfg.set_main_option("sqlalchemy.url", url)
        command.upgrade(cfg, "0078")
        with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
            conn.execute("SELECT set_config('mig_test.owner', %s, false)", (owner,))
            conn.execute(OWN_ALL)
        admin.execute(
            sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                sql.Identifier(name), sql.Identifier(owner)
            )
        )
        host = url.split("@", 1)[1]
        cfg.set_main_option("sqlalchemy.url", f"postgresql+psycopg://{owner}:{password}@{host}")
        with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
            before = _function(conn)
            security = (True, ["search_path=pg_catalog, public, pg_temp"], owner, True, False)
            assert before[:5] == security and before[6:] == ("0078", owner)
            command.upgrade(cfg, "0081")
            up = _function(conn)
            assert up[:5] == security and up[6:] == ("0081", owner)
            assert "u.email::text = p_email" in str(up[5]) and up[5] != before[5]
            command.downgrade(cfg, "0078")
            assert _function(conn) == before  # 0041's function, word for word
            command.upgrade(cfg, "0081")
            assert _function(conn) == up
    finally:
        admin.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )
        admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(owner)))
        admin.close()
