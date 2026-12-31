"""Every email that is tried again is sent at most once (ADR-038 §8, ``notifications.once``).

Postmark takes no idempotency key ("What is an idempotency key?", updated 2 Dec 2026), so an
email whose answer never came may have been accepted. Each email here goes through the real
``PostmarkMailer`` against ``httpx.MockTransport``: Postmark takes the request (it is counted),
then the answer times out (``httpx.ReadTimeout``: "Timed out while receiving data from the
host", httpx Exceptions, read 31 Dec 2026), or the worker stops before it is recorded (a
cancelled job: the job's deadline, a deploy). What tries it again is each site's own: the
next hourly or daily run, the job's retry, or the outbox's next attempt. The 422 answers copy
Postmark's documented body (``ErrorCode`` and ``Message``; API overview, read 31 Dec 2026).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from test_anomalies import SPIKE, steady
from test_anomalies import cost as anomaly_cost
from test_anomalies import run as detect_and_alert
from test_budgets import ACCOUNT, spend, workspace
from test_budgets import run as evaluate_budgets
from test_commitments import NOW as COMMITMENTS_NOW
from test_commitments import expiries, healthy_workspace, world  # noqa: F401 (fixture)
from test_crd_alerts import SEP30
from test_crd_alerts import setup as credits_setup
from test_cur_emails import rates
from test_digest import MONDAY, WEEK, member, recommendation
from test_digest import run as digest_run
from test_fx_stale import MON as FX_MON
from test_fx_stale import alerts_on  # noqa: F401 (fixture)
from test_fx_stale import manual as fx_manual
from test_monthly_report import DUE as REPORT_DUE
from test_monthly_report import SEP as REPORT_SEP
from test_monthly_report import run as monthly_run
from test_notifications import aws, connect  # noqa: F401 (fixture)
from test_review import runbook_lift

from cloudoptics.credits import alerts as credits
from cloudoptics.fx import stale
from cloudoptics.notifications import jobs as notification_jobs
from cloudoptics.notifications.email import Email, EmailError, PostmarkMailer, set_mailer
from cloudoptics.recommendations import jobs as recommendation_jobs

OK = {"ErrorCode": 0, "Message": "OK", "MessageID": "m", "SubmittedAt": "2026-12-31T00:00:00Z"}


class Postmark:
    """Postmark's /email behind the real mailer. ``then``: what follows an accepted request:
    ``"answer"`` (200), ``"time_out"`` (the answer never comes in time) or ``"stop"`` (the
    worker stops before it is recorded). ``lost``: addresses whose emails it accepts and whose
    answer times out, whatever ``then`` says. ``refuse``: addresses answered 422 with an
    ``ErrorCode``; Postmark's message names the address, as its 406 answer does."""

    def __init__(self) -> None:
        self.accepted: list[list[str]] = []
        self.then = "answer"
        self.lost: set[str] = set()
        self.refuse: dict[str, int] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        to = [a.strip() for a in json.loads(request.content)["To"].split(",")]
        refused = [a for a in to if a in self.refuse]
        if refused:
            code = self.refuse[refused[0]]
            message = (
                "You tried to send to recipient(s) that have been marked as inactive. Found "
                f"inactive addresses: {', '.join(refused)}."
                if code == 406
                else f"Invalid 'To' address: '{refused[0]}'."
            )
            return httpx.Response(422, json={"ErrorCode": code, "Message": message})
        self.accepted.append(to)
        if self.then == "time_out" or self.lost.intersection(to):
            raise httpx.ReadTimeout("timed out", request=request)
        if self.then == "stop":
            raise asyncio.CancelledError
        return httpx.Response(200, json={**OK, "To": ", ".join(to)})

    def got(self, address: str) -> int:
        """How many accepted emails went to the address."""
        return sum(address.lower() in to for to in self.accepted)


@pytest.fixture
async def postmark() -> AsyncIterator[Postmark]:
    server = Postmark()
    transport = httpx.AsyncClient(transport=httpx.MockTransport(server))
    set_mailer(PostmarkMailer("token", "from@example.com", transport))
    yield server
    set_mailer(None)
    await transport.aclose()


#: A site's runs: ``go(0)`` the first; ``go(1)`` what tries it again (its next run, or the
#: job's retry after the first raised). Returns the addresses its email goes to.
Go = Callable[[int], Awaitable[None]]


class Arranged:
    def __init__(self, to: list[str], go: Go) -> None:
        self.to = to
        self.go = go


Arrange = Callable[..., Awaitable[Arranged]]


async def admin_email(client: AsyncClient, headers: dict[str, str]) -> str:
    return str((await client.get("/v1/me", headers=headers)).json()["email"]).lower()


def job(run: Callable[[], Awaitable[Any]], retried: type[BaseException] = BaseException) -> Go:
    """A job's runs: the retry (``go(1)``) only after the first raised (procrastinate retries
    a job that raised; a worker that stopped is the same job run again)."""
    raised = False

    async def go(n: int) -> None:
        nonlocal raised
        if n == 0:
            try:
                await run()
            except retried:
                raised = True
                raise
        elif raised:
            await run()

    return go


async def digest_site(client: AsyncClient, login, owner_sql, request) -> Arranged:  # type: ignore[no-untyped-def]
    tenant, admin, connection = await workspace(client, login, owner_sql)
    anomaly_cost(owner_sql, tenant, connection, WEEK + timedelta(days=3), 12)

    async def go(n: int) -> None:
        await digest_run(tenant["id"], MONDAY + timedelta(hours=n))  # the next hourly run

    return Arranged([await admin_email(client, admin)], go)


async def anomaly_site(client: AsyncClient, login, owner_sql, request) -> Arranged:  # type: ignore[no-untyped-def]
    tenant, admin, connection = await workspace(client, login, owner_sql)
    steady(owner_sql, tenant, connection, SPIKE)
    anomaly_cost(owner_sql, tenant, connection, SPIKE, 400)

    async def go(n: int) -> None:
        await detect_and_alert(tenant["id"], SPIKE)  # the hourly poll

    return Arranged([await admin_email(client, admin)], go)


async def budget_site(client: AsyncClient, login, owner_sql, request) -> Arranged:  # type: ignore[no-untyped-def]
    tenant, admin, connection = await workspace(client, login, owner_sql)
    day = date(2026, 9, 5)
    spend(owner_sql, tenant, connection, day, ACCOUNT, 100)
    to = f"budget-{uuid.uuid4().hex[:6]}@example.com"
    r = await client.post(
        f"/v1/tenants/{tenant['id']}/budgets",
        json={"name": "USD", "amount": 50, "recipients": {"emails": [to]}},
        headers=admin,
    )
    assert r.status_code == 201, r.text

    async def go(n: int) -> None:
        await evaluate_budgets(tenant["id"], day)  # the hourly evaluation

    return Arranged([to], go)


async def commitment_site(client: AsyncClient, login, owner_sql, request) -> Arranged:  # type: ignore[no-untyped-def]
    from cloudoptics.commitments import service

    request.getfixturevalue("world")
    tenant, admin, connection = await healthy_workspace(client, login, owner_sql)
    tid = uuid.UUID(tenant["id"])
    await service.refresh(tid, uuid.UUID(connection))

    async def go(n: int) -> None:
        at = COMMITMENTS_NOW + timedelta(days=n)  # the next day's refresh
        owner_sql("UPDATE commitment SET last_seen_at = %s WHERE tenant_id = %s", at, str(tid))
        await expiries(tid, at)

    return Arranged([await admin_email(client, admin)], go)


async def credits_site(client: AsyncClient, login, owner_sql, request) -> Arranged:  # type: ignore[no-untyped-def]
    tenant, admin, _ = await credits_setup(client, login, owner_sql)
    tid = uuid.UUID(tenant["id"])

    async def go(n: int) -> None:
        # The next hourly run, past the first backoff and a stopped run's 30-minute claim.
        await credits.run(tid, SEP30 + timedelta(hours=n))

    return Arranged([await admin_email(client, admin)], go)


async def monthly_site(client: AsyncClient, login, owner_sql, request) -> Arranged:  # type: ignore[no-untyped-def]
    tenant, admin, connection = await workspace(client, login, owner_sql)
    owner_sql("UPDATE tenant SET time_zone = 'Africa/Lagos' WHERE id = %s", tenant["id"])
    for i in range(30):
        anomaly_cost(owner_sql, tenant, connection, REPORT_SEP + timedelta(days=i), 10)

    async def go(n: int) -> None:
        await monthly_run(tenant["id"], REPORT_DUE + timedelta(hours=n))  # the next hourly run

    return Arranged([await admin_email(client, admin)], go)


async def fx_site(client: AsyncClient, login, owner_sql, request) -> Arranged:  # type: ignore[no-untyped-def]
    settings = request.getfixturevalue("alerts_on")
    fx_manual(owner_sql, ("XEO", date(2026, 12, 1)))
    # The job raises when nobody got it, and is tried again 10 minutes later.
    return Arranged(
        sorted(settings.fx_rate_owners),
        job(lambda: stale.run(FX_MON), stale.StaleAlertNotSentError),
    )


async def connection_site(client: AsyncClient, login, owner_sql, request) -> Arranged:  # type: ignore[no-untyped-def]
    factory = request.getfixturevalue("aws")
    to = f"admin-once-{uuid.uuid4().hex[:6]}@example.com"
    tenant, connection, _ = await connect(client, login, to, factory)
    owner_sql("UPDATE cloud_connection SET health = 'failed' WHERE id = %s", connection)
    return Arranged([to], job(lambda: notification_jobs.connection_alert(tenant, connection)))


async def assignment_site(client: AsyncClient, login, owner_sql, request) -> Arranged:  # type: ignore[no-untyped-def]
    tenant, admin, _ = await workspace(client, login, owner_sql)
    to, _ = await member(client, login, owner_sql, tenant, "member")
    actor = (await client.get("/v1/me", headers=admin)).json()["id"]
    [(assignee,)] = owner_sql("SELECT id FROM app_user WHERE email = %s", to)
    rec = recommendation(owner_sql, tenant, "Delete volume one", 40, datetime.now(UTC))
    owner_sql("UPDATE recommendation SET assignee_id = %s WHERE id = %s", assignee, rec)

    async def run() -> None:
        await recommendation_jobs.assignment_email(tenant["id"], str(assignee), actor, rec, rec)

    return Arranged([to], job(run))


async def billing_site(client: AsyncClient, login, owner_sql, request) -> Arranged:  # type: ignore[no-untyped-def]
    from cloudoptics.billing import outbox as billing
    from cloudoptics.platform.db import get_sessionmaker
    from cloudoptics.platform.settings import get_settings

    to = f"billing-staff-{uuid.uuid4().hex[:6]}@cloudoptics.test"
    request.getfixturevalue("monkeypatch").setattr(get_settings(), "platform_admin_emails", to)
    async with get_sessionmaker()() as session, session.begin():
        await billing.alert(session, "deleted_workspace", "stripe", f"sub_{uuid.uuid4().hex}")
        [task] = billing.take(session)
    now = datetime.now(UTC)

    async def go(n: int) -> None:
        # The outbox's next attempt: after RETRY_AFTER, past the lease.
        await billing.run_task(task, now + n * (billing.LEASE + timedelta(minutes=1)))

    return Arranged([to], go)


SITES: dict[str, Arrange] = {
    "digest": digest_site,
    "anomaly": anomaly_site,
    "budget": budget_site,
    "commitment": commitment_site,
    "credits": credits_site,
    "monthly": monthly_site,
    "fx_stale": fx_site,
    "connection": connection_site,
    "assignment": assignment_site,
    "billing": billing_site,
}
#: The emails whose certain failures a later run tries again: an unknown outcome taken as a
#: failure sent them twice.
RETRIED = [
    "digest", "anomaly", "budget", "commitment", "credits", "monthly", "fx_stale", "billing",
]  # fmt: skip
#: Sent inside the transaction that recorded them, or recorded after: a worker that stopped
#: after Postmark took one sent it again.
CLAIMED = ["digest", "anomaly", "budget", "commitment", "credits", "connection", "assignment"]


async def arrange(name: str, client: AsyncClient, login, owner_sql, request) -> Arranged:  # type: ignore[no-untyped-def]
    return await SITES[name](client, login, owner_sql, request)


@pytest.mark.parametrize("site", RETRIED)
async def test_once_an_email_whose_answer_timed_out_is_not_sent_again(
    client: AsyncClient, login, owner_sql, request, postmark: Postmark, site: str
) -> None:
    """Postmark accepts it and the answer times out: its outcome is unknown, so the run that
    tries failures again does not send it again."""
    arranged = await arrange(site, client, login, owner_sql, request)
    postmark.then = "time_out"
    with contextlib.suppress(stale.StaleAlertNotSentError):  # before: so it was tried again
        await arranged.go(0)
    postmark.then = "answer"
    await arranged.go(1)
    assert [postmark.got(a) for a in arranged.to] == [1] * len(arranged.to), postmark.accepted


@pytest.mark.parametrize("site", CLAIMED)
async def test_once_a_worker_stopped_after_postmark_took_it_does_not_send_it_again(
    client: AsyncClient, login, owner_sql, request, postmark: Postmark, site: str
) -> None:
    """The email's line is claimed, and committed, before Postmark is called: a job stopped
    after Postmark accepted it (its deadline, a deploy) leaves the line ``sending``, and
    neither its retry nor the next run sends it again."""
    arranged = await arrange(site, client, login, owner_sql, request)
    postmark.then = "stop"
    with pytest.raises(asyncio.CancelledError):
        await arranged.go(0)
    postmark.then = "answer"
    await arranged.go(1)
    assert [postmark.got(a) for a in arranged.to] == [1] * len(arranged.to), postmark.accepted


@pytest.mark.parametrize("site", ["digest", "anomaly", "budget", "commitment", "connection",
                                  "assignment", "credits", "monthly"])  # fmt: skip
async def test_once_a_refused_send_logs_its_type_and_errorcode_never_the_address(
    client: AsyncClient, login, owner_sql, request, postmark: Postmark, site: str, caplog
) -> None:
    """Postmark's 406 message lists the inactive addresses: the log line says
    ``EmailError (ErrorCode 406)``, never Postmark's words."""
    arranged = await arrange(site, client, login, owner_sql, request)
    postmark.refuse = dict.fromkeys(arranged.to, 406)
    with caplog.at_level(logging.INFO):
        await arranged.go(0)
    said = [r.getMessage() for r in caplog.records if r.name.startswith("cloudoptics")]
    assert any("EmailError (ErrorCode 406)" in line for line in said), said
    assert not [line for line in said if "@" in line or "inactive addresses" in line], said


# The digest: one email per person and week, claimed first (ADR-038 §8) ---------------------


async def test_once_the_digest_rests_an_inactive_address_until_the_runbook_lifts_it(
    client: AsyncClient, login, owner_sql, postmark: Postmark, database: dict[str, str]
) -> None:
    """Postmark answers 422 with ``ErrorCode`` 406 for an address it suppressed (a hard bounce,
    a spam complaint, by hand) until someone reactivates it there ("Reactivating" only allows
    new messages: support article 903, updated 2 Dec 2026). The digest is not tried again that
    week, nor sent to that address in later weeks, until docs/11g RB-12 step 6 lifts it."""
    import psycopg

    tenant, admin, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    owner = await admin_email(client, admin)
    gone, _ = await member(client, login, owner_sql, tenant, "member")
    day = WEEK
    while day < WEEK + timedelta(days=21):  # bills for three weeks
        anomaly_cost(owner_sql, tenant, connection, day, 10)
        day += timedelta(days=1)
    postmark.refuse = {gone: 406}
    assert await digest_run(tid, MONDAY) == 1
    assert await digest_run(tid, MONDAY + timedelta(hours=1)) == 0  # not tried again
    assert owner_sql(
        "SELECT status, left(error, 38) FROM notification WHERE tenant_id = %s "
        "AND recipients = ARRAY[%s]::text[]",
        tid,
        gone,
    ) == [("skipped", "inactive recipient: postmark_422: 406:")]
    postmark.refuse = {}  # reactivated in Postmark alone: nothing tells us
    assert await digest_run(tid, MONDAY + timedelta(days=7)) == 1
    assert (postmark.got(owner), postmark.got(gone)) == (2, 0)
    week2 = owner_sql(
        "SELECT status, error FROM notification WHERE tenant_id = %s AND dedupe_key LIKE %s "
        "AND recipients = ARRAY[%s]::text[]",
        tid,
        "digest:2026-10-26:%",
        gone,
    )
    assert week2 == [("skipped", "inactive recipient: Postmark refused this address before")]
    # RB-12 step 6, run as written by the app's role (row security on), lifts it.
    app_url = database["app"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(app_url, autocommit=True) as conn:
        for statement in runbook_lift(tid, gone.upper()):
            conn.execute(statement)
    assert await digest_run(tid, MONDAY + timedelta(days=14)) == 2
    assert postmark.got(gone) == 1


async def two_readers(client: AsyncClient, login, owner_sql) -> tuple[Any, ...]:  # type: ignore[no-untyped-def]
    """A workspace whose admin reads USD and a member who reads GBP: one email each."""
    tenant, admin, connection = await workspace(client, login, owner_sql)
    me = (await client.get("/v1/me", headers=admin)).json()
    reader, reader_headers = await member(client, login, owner_sql, tenant, "member")
    r = await client.patch("/v1/me", json={"currency": "GBP"}, headers=reader_headers)
    assert r.is_success
    return tenant, connection, me, reader


async def test_once_an_anomaly_alert_sent_to_one_currency_is_not_sent_again_for_the_other(
    client: AsyncClient, login, owner_sql, postmark: Postmark
) -> None:
    """The alert goes as one email per reader's currency, and its lines are shared: Postmark
    took the USD email and refused the GBP one. The next hourly run sends neither again (it
    used to send both again, every hour): never twice, and the line says it went in part."""
    tenant, connection, me, reader = await two_readers(client, login, owner_sql)
    day = SPIKE
    rates(owner_sql, me["id"], [("GBP", day, 0.8)])
    steady(owner_sql, tenant, connection, day)
    anomaly_cost(owner_sql, tenant, connection, day, 400)
    postmark.refuse = {reader: 300}
    assert await detect_and_alert(tenant["id"], day) == 1
    postmark.refuse = {}
    assert await detect_and_alert(tenant["id"], day) == 0
    assert (postmark.got(me["email"]), postmark.got(reader)) == (1, 0)
    [(status, error)] = owner_sql(
        "SELECT status, error FROM notification WHERE tenant_id = %s AND kind = 'anomaly_alert'",
        tenant["id"],
    )
    assert status == "sent" and error.startswith("partly sent (1 of 2): postmark_422: 300")


async def test_once_a_budget_alert_sent_to_one_currency_is_not_sent_again_for_the_other(
    client: AsyncClient, login, owner_sql, postmark: Postmark
) -> None:
    tenant, connection, me, reader = await two_readers(client, login, owner_sql)
    day = date(2025, 3, 10)
    rates(owner_sql, me["id"], [("GBP", day, 0.8)])
    spend(owner_sql, tenant, connection, day, ACCOUNT, 100)
    [(reader_id,)] = owner_sql("SELECT id FROM app_user WHERE email = %s", reader)
    owner_sql(
        "INSERT INTO budget (id, tenant_id, name, scope, amount, currency, thresholds, "
        "recipients) VALUES (gen_random_uuid(), %s, 'Both', '{\"type\": \"tenant\"}', 50, "
        '\'USD\', \'[{"kind": "actual", "percent": 100}]\', %s)',
        tenant["id"],
        '{"users": ["' + me["id"] + '", "' + str(reader_id) + '"]}',
    )
    postmark.refuse = {reader: 300}
    assert await evaluate_budgets(tenant["id"], day) == 1
    postmark.refuse = {}
    assert await evaluate_budgets(tenant["id"], day) == 0
    assert (postmark.got(me["email"]), postmark.got(reader)) == (1, 0)
    [(status, error)] = owner_sql(
        "SELECT status, error FROM notification WHERE tenant_id = %s AND kind = 'budget_alert'",
        tenant["id"],
    )
    assert status == "sent" and error.startswith("partly sent (1 of 2): postmark_422: 300")


# The claim itself ----------------------------------------------------------------------------


async def test_once_a_claim_takes_every_line_or_none_and_never_one_sent_or_in_doubt(
    client: AsyncClient, login, owner_sql
) -> None:
    """A run that read the log before another run claimed (or sent) a line gets nothing: a
    line sent, being sent or skipped is never claimed; a failed one is, unless that email never
    tries a failure again; and one email's lines are claimed all together or not at all."""
    from cloudoptics.notifications import once
    from cloudoptics.platform.db import get_sessionmaker, scope

    tenant, _, _ = await workspace(client, login, owner_sql)
    tid = uuid.UUID(tenant["id"])
    for status in ("sent", "sending", "skipped", "failed"):
        owner_sql(
            "INSERT INTO notification (id, tenant_id, kind, dedupe_key, recipients, subject, "
            "status) VALUES (gen_random_uuid(), %s, 'anomaly_alert', %s, '{}', 's', %s)",
            tenant["id"],
            f"anomaly:{status}",
            status,
        )

    async def claim(*keys: str, again: bool = True) -> once.Claimed | None:
        async with get_sessionmaker()() as session, session.begin():
            await scope(session, tenant_id=tid)
            lines = [once.Line("anomaly_alert", f"anomaly:{k}") for k in keys]
            return await once.claim(session, tid, lines, ["a@example.com"], "s", again=again)

    def status(key: str) -> list[tuple[Any, ...]]:
        return owner_sql(
            "SELECT status FROM notification WHERE tenant_id = %s AND dedupe_key = %s",
            tenant["id"],
            f"anomaly:{key}",
        )

    for taken in ("sent", "sending", "skipped"):
        assert await claim(taken) is None
        assert status(taken) == [(taken,)]
    assert await claim("new", "sent") is None  # all or none
    assert status("new") == []
    assert await claim("failed", again=False) is None
    got = await claim("failed", "new")
    assert got is not None and len(got.ids) == 2 and not got.rested
    assert status("failed") == status("new") == [("sending",)]


# Two runs at the same moment (two connections) ---------------------------------------------


async def claim_and_hold(
    tid: uuid.UUID, key: str, hold: asyncio.Event | None, out: list[Any]
) -> None:
    """One run's claim of an anomaly line, its transaction kept open until ``hold`` is set."""
    from cloudoptics.notifications import once
    from cloudoptics.platform.db import get_sessionmaker, scope

    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tid)
        lines = [once.Line("anomaly_alert", key)]
        out.append(await once.claim(session, tid, lines, ["a@example.com"], "s"))
        if hold is not None:
            await hold.wait()


@pytest.mark.parametrize("before", [None, "failed"])
async def test_once_two_runs_claiming_one_line_at_the_same_moment_get_it_once(
    client: AsyncClient, login, owner_sql, before: str | None
) -> None:
    """The first run's claim is made and not yet committed when the second claims the same
    line (new, or failed before): the second waits on the first (the email log's unique key,
    or the row's lock) and, once the first commits, gets nothing. A check first and a write
    after would let both through."""
    tenant, _, _ = await workspace(client, login, owner_sql)
    tid = uuid.UUID(tenant["id"])
    key = f"anomaly:race-{uuid.uuid4().hex[:6]}"
    if before:
        owner_sql(
            "INSERT INTO notification (id, tenant_id, kind, dedupe_key, recipients, subject, "
            "status) VALUES (gen_random_uuid(), %s, 'anomaly_alert', %s, '{}', 's', %s)",
            tenant["id"],
            key,
            before,
        )
    hold = asyncio.Event()
    first: list[Any] = []
    second: list[Any] = []
    a = asyncio.create_task(claim_and_hold(tid, key, hold, first))
    while not first:
        await asyncio.sleep(0.01)
    b = asyncio.create_task(claim_and_hold(tid, key, None, second))
    await asyncio.sleep(0.5)
    assert not b.done() and second == []  # waiting behind the first run's claim
    hold.set()
    await asyncio.gather(a, b)
    assert first[0] is not None and len(first[0].ids) == 1
    assert second == [None]
    assert owner_sql(
        "SELECT status FROM notification WHERE tenant_id = %s AND dedupe_key = %s",
        tenant["id"],
        key,
    ) == [("sending",)]


async def test_once_two_runs_sending_one_email_at_the_same_moment_send_it_once(
    client: AsyncClient, login, owner_sql, postmark: Postmark, monkeypatch
) -> None:
    """Two runs (two connections) reach the claim of the same email together (a barrier):
    Postmark is called once, and the other run gets nothing."""
    from cloudoptics.notifications import once

    tenant, _, _ = await workspace(client, login, owner_sql)
    tid = uuid.UUID(tenant["id"])
    barrier = asyncio.Barrier(2)
    claim = once.claim

    async def together(*args: Any, **kwargs: Any) -> once.Claimed | None:
        await barrier.wait()  # both runs' claim transactions are open
        return await claim(*args, **kwargs)

    monkeypatch.setattr(once, "claim", together)
    to = f"race-{uuid.uuid4().hex[:6]}@example.com"
    lines = [once.Line("anomaly_alert", f"anomaly:{uuid.uuid4()}")]
    emails = [Email([to], "s", "t", "h", tag="anomaly-alert")]
    results = await asyncio.gather(
        *(once.send(tid, lines, emails, what="anomaly alert", ref="race") for _ in range(2))
    )
    assert postmark.got(to) == 1, postmark.accepted
    assert sorted(r is None for r in results) == [False, True]


# Mixed outcomes: one alert, one email per reader's currency ---------------------------------


@pytest.mark.parametrize(
    ("outcomes", "status", "error"),
    [
        (["sent", "sent"], "sent", None),
        (["sent", "unknown"], "sending", "outcome unknown (1 of 2 sent): unknown"),
        (["unknown", "sent", "failed"], "sending", "outcome unknown (1 of 3 sent): unknown"),
        (["unknown", "failed"], "sending", "outcome unknown: unknown"),
        (["sent", "failed"], "sent", "partly sent (1 of 2): failed"),
        (["inactive", "sent"], "sent", "partly sent (1 of 2): inactive"),
        (["failed", "inactive"], "failed", "failed"),
        (["inactive", "failed"], "failed", "failed"),
        (["inactive", "inactive"], "skipped", "inactive recipient: inactive"),
    ],
)
def test_once_the_emails_of_one_alert_give_its_line_one_status(
    outcomes: list[str], status: str, error: str | None
) -> None:
    """Any email that may have gone keeps the line ``sending`` (never sent again, counted as
    unknown by docs/11g RB-12 step 6), and its error says how many certainly went; some sent
    and the others certainly refused is ``sent``; a certain failure with an inactive address
    is ``failed`` (tried again: the inactive address is refused again, nothing more)."""
    from cloudoptics.notifications import once

    results: list[tuple[Any, str | None]] = [(o, None if o == "sent" else o) for o in outcomes]
    outcome, note = once.combine(results)
    assert (once.STATUS_AFTER[outcome], note) == (status, error)


async def test_once_an_alert_sent_to_one_currency_and_unknown_for_the_other_stays_unknown(
    client: AsyncClient, login, owner_sql, postmark: Postmark, caplog
) -> None:
    """Postmark took the USD email and the GBP one's answer never came: the line stays
    ``sending`` (unknown, never sent again; docs/11g RB-12 step 6 finds it), not ``sent``,
    and the worker log says how many of the emails went."""
    tenant, connection, me, reader = await two_readers(client, login, owner_sql)
    day = SPIKE
    rates(owner_sql, me["id"], [("GBP", day, 0.8)])
    steady(owner_sql, tenant, connection, day)
    anomaly_cost(owner_sql, tenant, connection, day, 400)
    postmark.lost = {reader}
    with caplog.at_level(logging.WARNING):
        assert await detect_and_alert(tenant["id"], day) == 1
    postmark.lost = set()
    assert await detect_and_alert(tenant["id"], day) == 0
    assert (postmark.got(me["email"]), postmark.got(reader)) == (1, 1)
    [(status, error)] = owner_sql(
        "SELECT status, error FROM notification WHERE tenant_id = %s AND kind = 'anomaly_alert'",
        tenant["id"],
    )
    assert status == "sending" and error == (
        "outcome unknown (1 of 2 sent): postmark_unreachable: ReadTimeout"
    )
    said = [r.getMessage() for r in caplog.records if r.name.startswith("cloudoptics")]
    assert [s for s in said if s.endswith(": 1 of 2 sent; the others are not tried again, "
                                          "so nobody gets it twice")], said  # fmt: skip


async def test_once_an_alert_refused_for_one_currency_and_inactive_for_the_other_is_tried_again(
    client: AsyncClient, login, owner_sql, postmark: Postmark
) -> None:
    """Postmark certainly refused the USD email (``ErrorCode`` 300) and refused the GBP
    reader's address as inactive (406): nobody got it, so the line is ``failed`` and the next
    run tries it again. The USD reader gets it once; the inactive address is refused again."""
    tenant, connection, me, reader = await two_readers(client, login, owner_sql)
    day = SPIKE
    rates(owner_sql, me["id"], [("GBP", day, 0.8)])
    steady(owner_sql, tenant, connection, day)
    anomaly_cost(owner_sql, tenant, connection, day, 400)
    postmark.refuse = {me["email"]: 300, reader: 406}
    assert await detect_and_alert(tenant["id"], day) == 0

    def line() -> list[tuple[Any, ...]]:
        return owner_sql(
            "SELECT status, left(error, 16) FROM notification WHERE tenant_id = %s "
            "AND kind = 'anomaly_alert'",
            tenant["id"],
        )

    assert line() == [("failed", "postmark_422: 30")]
    postmark.refuse = {reader: 406}
    assert await detect_and_alert(tenant["id"], day) == 1
    assert await detect_and_alert(tenant["id"], day) == 0
    assert (postmark.got(me["email"]), postmark.got(reader)) == (1, 0)
    assert line() == [("sent", "partly sent (1 o")]


# The cost map's staff emails ------------------------------------------------------------------


async def test_once_a_refused_catalogue_email_neither_fails_its_job_nor_logs_postmark_words(
    postmark: Postmark, monkeypatch, caplog
) -> None:
    """``catalogue.freshness`` and ``catalogue.verify_prices`` email staff and have no retry.
    Postmark refuses the staff address as inactive (406), and its message names it. The job
    ends as usual, and its log has the type and the ``ErrorCode`` only. Had the error escaped,
    Procrastinate would log the failed job with its traceback (``exc_info``, procrastinate
    3.12.0 worker.py), and that record is checked too."""
    from cloudoptics.costmap import deploy_jobs
    from cloudoptics.platform.settings import get_settings

    staff = f"staff-{uuid.uuid4().hex[:6]}@cloudoptics.test"
    monkeypatch.setattr(get_settings(), "costmap_deploy", True)
    monkeypatch.setattr(get_settings(), "platform_admin_emails", staff)
    postmark.refuse = {staff: 406}
    stale_ids: list[str] = []
    with caplog.at_level(logging.DEBUG):
        try:
            stale_ids = await deploy_jobs.freshness_run(date(2031, 1, 1))
        except Exception as exc:  # what the worker logs for a job that failed, no retry left
            logging.getLogger("procrastinate.worker").error(
                "Job catalogue.freshness ended with status: Error", exc_info=exc
            )
    said = [logging.Formatter().format(r) for r in caplog.records]
    assert any("EmailError (ErrorCode 406)" in line for line in said), said
    assert not [line for line in said if "@" in line or "inactive" in line.lower()], said
    assert stale_ids  # the job ended as usual


# The monthly report sent again by an admin ----------------------------------------------------


async def report_world(client: AsyncClient, login, owner_sql) -> tuple[Any, ...]:  # type: ignore[no-untyped-def]
    """A workspace with September's bills, its admin's headers and address, and the URL that
    sends September's report again."""
    tenant, admin, connection = await workspace(client, login, owner_sql)
    owner_sql("UPDATE tenant SET time_zone = 'Africa/Lagos' WHERE id = %s", tenant["id"])
    for i in range(30):
        anomaly_cost(owner_sql, tenant, connection, REPORT_SEP + timedelta(days=i), 10)
    url = f"/v1/tenants/{tenant['id']}/reports/{REPORT_SEP:%Y-%m}/send"
    return tenant, admin, await admin_email(client, admin), url


def report_lines(owner_sql, tenant: dict[str, Any]) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    return owner_sql(
        "SELECT status FROM notification WHERE tenant_id = %s AND kind = 'monthly_report'",
        tenant["id"],
    )


def report_audits(owner_sql, tenant: dict[str, Any]) -> list[Any]:  # type: ignore[no-untyped-def]
    """What each ``report.sent`` audit row says went out: counts only, no address."""
    rows = owner_sql(
        "SELECT after FROM audit_log WHERE tenant_id = %s AND action = 'report.sent' ORDER BY id",
        tenant["id"],
    )
    return [after for (after,) in rows]


@pytest.mark.parametrize("then", ["time_out", "stop"])
async def test_once_an_admins_resend_with_no_clear_answer_is_not_sent_again_by_the_job(
    client: AsyncClient, login, owner_sql, postmark: Postmark, then: str
) -> None:
    """An admin sends the month's report again on its day, and the answer never comes (or the
    request stops after Postmark took it): each line was claimed before Postmark was called,
    so it stays ``sending``, and the job's hourly runs that day do not send it again. The
    answer says that one may already have it (``heldBack``), not that nobody gets it."""
    tenant, admin, me, url = await report_world(client, login, owner_sql)
    postmark.then = then
    if then == "stop":
        with pytest.raises(asyncio.CancelledError):
            await client.post(url, headers=admin)
    else:
        r = await client.post(url, headers=admin)
        assert r.status_code == 200, r.text
        assert (r.json()["sentTo"], r.json()["heldBack"]) == (0, 1)
        assert report_audits(owner_sql, tenant) == [{"sentTo": 0, "heldBack": 1}]
    postmark.then = "answer"
    for hour in range(2):
        await monthly_run(tenant["id"], REPORT_DUE + timedelta(hours=hour))
    assert postmark.got(me) == 1, postmark.accepted
    assert report_lines(owner_sql, tenant) == [("sending",)]


class GatedMailer:
    """A mailer whose answers are planned, in order (``then``): "ok", "refused" (a certain
    refusal, as Postmark's 429) or "lost" (no answer: a read timeout). A held call waits at
    its gate; calls past the plan are accepted at once."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str]]] = []
        self.plan: list[tuple[asyncio.Event, str]] = []
        self.entered: list[asyncio.Event] = []

    def then(self, answer: str, *, hold: bool = False) -> asyncio.Event:
        gate = asyncio.Event()
        if not hold:
            gate.set()
        self.plan.append((gate, answer))
        self.entered.append(asyncio.Event())
        return gate

    async def send(self, email: Email) -> None:
        i = len(self.calls)
        gate, answer = self.plan[i] if i < len(self.plan) else (None, "ok")
        self.calls.append((answer, list(email.to)))
        if gate is not None:
            self.entered[i].set()
            await gate.wait()
        if answer == "refused":
            raise EmailError("postmark_429", refused=True)
        if answer == "lost":
            raise httpx.ReadTimeout("timed out")

    def got(self, address: str) -> int:
        """How many emails to the address were accepted."""
        return sum(answer == "ok" and address in to for answer, to in self.calls)


async def test_once_an_admins_resend_holds_back_a_line_whose_earlier_send_is_unknown(
    client: AsyncClient, login, owner_sql
) -> None:
    """The job's send to the reader had no clear answer (its line stays ``sending``), then
    the admin sends the report again: that reader may have it already, so it is not sent to
    them again; the answer and the audit row count them as held back (a count, no address),
    and the line stays ``sending``."""
    tenant, admin, me, url = await report_world(client, login, owner_sql)
    mailer = GatedMailer()
    mailer.then("lost")
    set_mailer(mailer)
    try:
        await monthly_run(tenant["id"], REPORT_DUE)
        assert report_lines(owner_sql, tenant) == [("sending",)]
        r = await client.post(url, headers=admin)
    finally:
        set_mailer(None)
    assert r.status_code == 200, r.text
    assert mailer.calls == [("lost", [me])]  # the job's only
    assert report_lines(owner_sql, tenant) == [("sending",)]
    assert (r.json()["sentTo"], r.json()["heldBack"]) == (0, 1)
    assert report_audits(owner_sql, tenant) == [{"sentTo": 0, "heldBack": 1}]


async def test_once_an_admins_resend_never_takes_a_line_the_job_is_sending(
    client: AsyncClient, login, owner_sql
) -> None:
    """The job's send to the reader is in flight when the admin sends the report again. The
    admin's resend holds that line back. The job's certain refusal then makes it ``failed``,
    and the job's next run sends it: the reader gets one copy. (Taking the job's line, the
    admin's send went too, its ``sent`` was lost behind the job's ``failed``, and the next run
    sent a second copy.)"""
    tenant, admin, me, url = await report_world(client, login, owner_sql)
    mailer = GatedMailer()
    job_gate = mailer.then("refused", hold=True)
    admin_gate = mailer.then("ok", hold=True)
    set_mailer(mailer)
    try:
        job = asyncio.create_task(monthly_run(tenant["id"], REPORT_DUE))
        await asyncio.wait_for(mailer.entered[0].wait(), 10)
        post = asyncio.create_task(client.post(url, headers=admin))
        admin_sends = asyncio.create_task(mailer.entered[1].wait())
        # The admin's request ends, or its send waits at its gate: the job's refusal first.
        await asyncio.wait({post, admin_sends}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        admin_sends.cancel()
        job_gate.set()
        await job
        admin_gate.set()
        r = await post
        await monthly_run(tenant["id"], REPORT_DUE + timedelta(hours=1))
    finally:
        set_mailer(None)
    assert r.status_code == 200, r.text
    assert mailer.got(me) == 1, mailer.calls
    assert report_lines(owner_sql, tenant) == [("sent",)]
    assert (r.json()["sentTo"], r.json()["heldBack"]) == (0, 1)


# The assignment email, queued -------------------------------------------------------------------


async def test_once_an_assignment_email_is_queued_after_the_assignment_commits(
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """With a job queue, the assignment's email job is queued once the request's change has
    committed: a job that ran first would find no assignment and send nothing."""
    from cloudoptics.platform import jobs as platform_jobs
    from cloudoptics.platform.settings import get_settings

    tenant, admin, _ = await workspace(client, login, owner_sql)
    to, _ = await member(client, login, owner_sql, tenant, "member")
    [(assignee,)] = owner_sql("SELECT id::text FROM app_user WHERE email = %s", to)
    rec = recommendation(owner_sql, tenant, "Delete volume one", 40, datetime.now(UTC))
    seen: list[list[tuple[Any, ...]]] = []

    async def queued(app: Any, tenant_id: str, assignee_id: str, *rest: Any) -> None:
        # What the job would read when it runs: another connection sees committed rows only.
        seen.append(owner_sql("SELECT assignee_id::text FROM recommendation WHERE id = %s", rec))

    monkeypatch.setattr(recommendation_jobs, "defer_assignment_email", queued)
    monkeypatch.setattr(platform_jobs, "get_job_app", lambda: None)
    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    r = await client.patch(
        f"/v1/tenants/{tenant['id']}/recommendations/{rec}",
        json={"assigneeId": assignee},
        headers=admin,
    )
    assert r.status_code == 200, r.text
    assert seen == [[(assignee,)]]


async def test_once_an_assignment_email_that_cannot_be_queued_logs_the_runbooks_line(
    client: AsyncClient, login, owner_sql, monkeypatch, caplog
) -> None:
    """The assignment commits, then its email job cannot be queued (the database went away):
    the change stands, nothing is claimed, and the API logs the line RB-12 names (docs/11g),
    with ids and the error type only."""
    from cloudoptics.platform import jobs as platform_jobs
    from cloudoptics.platform.settings import get_settings

    tenant, admin, _ = await workspace(client, login, owner_sql)
    to, _ = await member(client, login, owner_sql, tenant, "member")
    [(assignee,)] = owner_sql("SELECT id::text FROM app_user WHERE email = %s", to)
    rec = recommendation(owner_sql, tenant, "Delete volume one", 40, datetime.now(UTC))

    async def lost(*_: Any) -> None:
        raise ConnectionRefusedError(to)

    monkeypatch.setattr(recommendation_jobs, "defer_assignment_email", lost)
    monkeypatch.setattr(platform_jobs, "get_job_app", lambda: None)
    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    with caplog.at_level(logging.WARNING):
        r = await client.patch(
            f"/v1/tenants/{tenant['id']}/recommendations/{rec}",
            json={"assigneeId": assignee},
            headers=admin,
        )
    assert r.status_code == 200, r.text
    assert owner_sql("SELECT assignee_id::text FROM recommendation WHERE id = %s", rec) == [
        (assignee,)
    ]
    assert owner_sql("SELECT 1 FROM notification WHERE tenant_id = %s", tenant["id"]) == []
    said = [m for m in caplog.messages if "after-commit" in m]
    assert len(said) == 1 and re.fullmatch(
        r"after-commit _email_assignee\.<locals>\.send for assignment [0-9a-f-]{36}, "
        rf"tenant {tenant['id']} not finished: ConnectionRefusedError",
        said[0],
    ), said
    assert "@" not in "".join(caplog.messages)
