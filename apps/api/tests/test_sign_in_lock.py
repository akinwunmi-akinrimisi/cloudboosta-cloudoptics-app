"""Sign-in takes no row lock for an unchanged user (migration 0081, ADR-029 §2a).

Every signed-in request calls ``app_user_sign_in()``. Before 0081 its ``ON CONFLICT DO UPDATE``
locked the user's row on every call until the request's transaction ended, so one person's
parallel requests ran one at a time, each holding a pooled connection while it waited, and
other workspaces queued behind them (review of PR #203, reproduced here).
"""

from __future__ import annotations

import asyncio
import gc
import re
import secrets
import time
import uuid
from collections.abc import Iterator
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

# Wall-clock bounds on parallel sign-ins (3a-3).
# CI runs this module's tests alone in the timing shard (docs/11f §1.7).
pytestmark = pytest.mark.timing

HANDLER_S = 0.4  # stands in for a request's own SQL time, inside its transaction
SIGN_IN = (
    "SELECT id, email, display_name, outcome, released, created "
    "FROM app_user_sign_in(%s, %s, %s, %s, %s)"
)
LOCK_WAITERS = (
    "SELECT count(*) FROM pg_stat_activity WHERE usename = 'cloudoptics_app' "
    "AND datname = current_database() AND wait_event_type = 'Lock'"
)
DB_WAIT = re.compile(r"^db-wait;dur=(\d+\.\d)$")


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


# --- Through the API: one person's wave no longer queues everyone ---------------------------


class Overlap:
    """Counts the handlers inside ``slow`` at once: the structure of a wave, not its wall time.

    ``most``: the most of the wave's handlers running together. ``while_b_waited``: the most of
    them running together at a handler start that came after the other user's request was sent
    and before its own handler began, so how much of the pool did the wave's work while it
    waited. Counted at entries only: a snapshot when it is sent would count handlers that were
    already running (``Event.set()`` wakes the sender on a later loop pass)."""

    def __init__(self, b_id: str) -> None:
        self.b_id = b_id
        self.live = self.most = self.while_b_waited = 0
        self.b_waiting = False
        self.wave_running = asyncio.Event()

    def entered(self) -> None:
        self.live += 1
        self.most = max(self.most, self.live)
        if self.b_waiting:
            self.while_b_waited = max(self.while_b_waited, self.live)
        self.wave_running.set()

    def b_sent(self) -> None:
        self.b_waiting = True


@pytest.fixture
def no_gc_pause() -> Iterator[None]:
    """No cyclic garbage collection during the test, as ``timeit`` times code (Python docs). A
    collection stops the event loop, so every handler under way ends that much later; in CI's
    whole-suite session one full collection took 816 ms (PR #225). Collected first, so nothing
    is due, and switched back on afterwards."""
    gc.collect()
    was_on = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_on:
            gc.enable()


@pytest.mark.usefixtures("no_gc_pause")
async def test_3a_3_one_users_parallel_requests_no_longer_wait_on_each_other_or_others(
    client: Any, login: Any, database: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's experiment: six requests from one user at once, and another user's
    request once they are under way, on the API's pool of 3. Before 0081 the six ran one after
    another (each waiting on the row lock while holding a connection), so at most one of them
    was ever in its handler, and the other user waited behind that queue.

    Judged by structure: the handlers that ran at once, the lock waits in pg_stat_activity, the
    other user's wait for a connection, and one coarse bound that a serialised wave (six handler
    times, 2.4 s) cannot meet. It used to compare the two waves' wall times, which failed on
    main's CI (71bdde0: 2.01 s against 2 x 0.84 s). PR #225's probe reproduced it on the same
    test set with no lock wait and three handlers at once in both waves: a full garbage
    collection of the whole suite's heap (816 ms over 1.28 M objects) stopped the event loop
    inside the one-user wave. ``no_gc_pause`` keeps collections out of it."""
    assert db.pool_settings("main")["pool_size"] == 3
    a = await login()
    b = await login()
    others = [await login() for _ in range(6)]
    for headers in (a, *others):  # users exist, the pool is open
        assert (await client.get("/v1/me", headers=headers)).status_code == 200
    me_b = await client.get("/v1/me", headers=b)
    assert me_b.status_code == 200

    real = identity_routes._me
    seen = Overlap(b_id=me_b.json()["id"])

    async def slow(user: Any, session: Any) -> Any:
        if str(user.id) == seen.b_id:
            seen.b_waiting = False
            await asyncio.sleep(HANDLER_S)
            return await real(user, session)
        seen.entered()
        try:
            await asyncio.sleep(HANDLER_S)
        finally:
            seen.live -= 1
        return await real(user, session)

    monkeypatch.setattr(identity_routes, "_me", slow)

    # The control: six people's requests at once overlap on the pool of 3.
    rs = await asyncio.gather(*(client.get("/v1/me", headers=h) for h in others))
    assert {r.status_code for r in rs} == {200}
    assert seen.most >= 2, f"six people's requests never overlapped (most {seen.most})"
    seen = Overlap(b_id=seen.b_id)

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

    async def other_user() -> Any:
        # Sent once the wave is in its handlers, so it queues behind the wave on the pool.
        await asyncio.wait_for(seen.wave_running.wait(), timeout=30)
        seen.b_sent()
        return await client.get("/v1/me", headers=b)

    watcher = asyncio.create_task(watch())
    started = time.monotonic()
    try:
        b_reply, wave = await asyncio.gather(
            other_user(), asyncio.gather(*(client.get("/v1/me", headers=a) for _ in range(6)))
        )
        one_user = time.monotonic() - started
    finally:
        stop.set()
        await watcher
    assert b_reply.status_code == 200 and {r.status_code for r in wave} == {200}

    assert peak == 0, f"{peak} requests waited on a lock"
    # One person's six requests filled the pool, as six people's do, not one at a time (the pool
    # is warm by now, so every connection is free when the wave starts).
    pool = db.pool_settings("main")["pool_size"]
    assert seen.most >= pool, f"one user's requests never filled the pool (most {seen.most})"
    # The other user's request queued for a free connection behind the wave's last three (about
    # two handler times), and meanwhile the pool did the wave's work in parallel: with no lock
    # wait above, it waited on the pool only, not behind one person's lock queue.
    timing = DB_WAIT.match(b_reply.headers.get("server-timing", ""))
    assert timing is not None, b_reply.headers.get("server-timing")
    assert float(timing.group(1)) >= HANDLER_S * 1000 / 2, timing.group(0)
    assert seen.while_b_waited >= 2, f"at most {seen.while_b_waited} handlers ran while it waited"
    # A coarse bound only: one at a time takes six handler times (2.4 s); this takes about 1.2.
    assert one_user < 6 * HANDLER_S, one_user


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
