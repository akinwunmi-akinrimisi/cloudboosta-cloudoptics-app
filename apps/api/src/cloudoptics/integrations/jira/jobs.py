"""Creating the Jira issue: the outbox job (ADR-033 §6).

``jira_issue_link`` is the outbox: the request that asks for an issue writes a ``queued`` row in
its own transaction, and only after that transaction commits is the job started (inline jobs)
or queued (``integrations:jira.create_issue``). A request that rolls back leaves nothing to
send; a queue that was down leaves the row, which the sweep (every 5 minutes) queues again.

One run:

1. claims the row (``queued`` to ``sending``, one attempt more) in one short transaction that
   commits on its own; then reads what the issue says in a second one. Anything that breaks
   while the issue is written fails the link (``not_prepared``, or ``bad_description`` when the
   document breaks Atlassian's rules): it is never rolled back to ``queued`` for the sweep to
   pick up forever;
2. calls Jira with no database connection held (ADR-029 §8): a renewal first if the access
   token is due, ``POST /rest/api/3/issue``, and on a 401 one forced renewal and one more try
   (a 401 is a definite "not created");
3. records the outcome in a second short transaction, the audit row last.

Outcomes, by what Jira's answer allows (client.JiraError):

- 201: ``created``, with the issue key and its address on the site (``/browse/KEY``);
- a 429 to Create issue itself: ``failed`` ``rate_limited``, not sent again on its own.
  Atlassian: "Only retry if the API is idempotent and the response includes a Retry-After
  header" (Rate limiting, last updated 22 Dec 2026), and Create issue is not idempotent. The
  person may ask again once ``Retry-After`` has passed (``not_before``);
- a 429 or no answer before Create issue was sent (the token renewal, a connection that never
  opened: ``rate_limited``, ``unavailable``): ``queued`` again, not before ``Retry-After`` (the
  minimum) or the backoff, with jitter (0.7 to 1.3); after ``MAX_ATTEMPTS`` it fails;
- a definite refusal (4xx): ``failed`` ``jira_refused``;
- anything that may have created the issue (a 5xx, a timeout after sending, a 201 we cannot
  read): ``failed`` ``unconfirmed``, never sent again on its own. Create issue has no
  idempotency key, so a second send could make a second issue; the person checks Jira first;
- a row left ``sending`` for ``STALE_SENDING`` (the worker died mid-call): ``unconfirmed`` too.
"""

from __future__ import annotations

import asyncio
import logging
import random
import uuid
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any

import procrastinate
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.audit import log as audit
from cloudoptics.audit.log import Actor
from cloudoptics.fx.view import as_view_currency, wording
from cloudoptics.integrations.jira import adf, client, tokens, words
from cloudoptics.platform.db import get_sessionmaker, scheduler_scope, scope
from cloudoptics.platform.jobs import defer_once
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

blueprint = procrastinate.Blueprint()

QUEUE = "notifications"
CREATE_TASK = "integrations:jira.create_issue"
MAX_ATTEMPTS = 5
BACKOFF_BASE_S = 30
BACKOFF_MAX_S = 15 * 60
STALE_SENDING = timedelta(minutes=15)
JITTER = (0.7, 1.3)

CLAIM = text(
    "UPDATE jira_issue_link SET status = 'sending', attempts = attempts + 1, "
    "sending_at = now(), error_code = NULL "
    "WHERE id = :id AND status = 'queued' AND not_before <= now() "
    "RETURNING id, recommendation_id, cloud_id, site_url, project_id, issue_type_id, "
    "requested_by, attempts"
)
READ_RECOMMENDATION = text(
    "SELECT id, rule_id, provider, provider_account_id AS account_id, region_id, resource_id, "
    "title, cost_now_usd_month, cost_after_usd_month, savings_usd_month, savings_basis, "
    "reversibility, evidence, fix FROM recommendation WHERE id = :id"
)
REQUESTER_CURRENCY = text(
    "SELECT u.currency FROM app_user u "
    "JOIN membership m ON m.user_id = u.id AND m.tenant_id = :t WHERE u.id = :u"
)
MARK_CREATED = text(
    "UPDATE jira_issue_link SET status = 'created', issue_id = :issue_id, issue_key = :key, "
    "issue_url = :url, created_at = now(), error_code = NULL "
    "WHERE id = :id AND status = 'sending' RETURNING id"
)
# ``not_before``: when asking again is allowed (Retry-After after a 429 to Create issue).
MARK_FAILED = text(
    "UPDATE jira_issue_link SET status = 'failed', error_code = :code, "
    "not_before = now() + make_interval(secs => :wait) "
    "WHERE id = :id AND status = 'sending' RETURNING id"
)
REQUEUE = text(
    "UPDATE jira_issue_link SET status = 'queued', error_code = :code, "
    "not_before = now() + make_interval(secs => :wait) "
    "WHERE id = :id AND status = 'sending' RETURNING not_before"
)
# Through ``scheduler_read`` (migration 0086): ids only, across workspaces.
DUE_LINKS = text(
    "SELECT tenant_id, id FROM jira_issue_link "
    "WHERE status = 'queued' AND not_before <= now() ORDER BY not_before LIMIT 500"
)
STALE_LINKS = text(
    "SELECT tenant_id, id FROM jira_issue_link WHERE status = 'sending' "
    "AND sending_at < now() - make_interval(secs => :stale) LIMIT 500"
)
FAIL_STALE = text(
    "UPDATE jira_issue_link SET status = 'failed', error_code = 'unconfirmed' "
    "WHERE id = :id AND status = 'sending' AND sending_at < now() - make_interval(secs => :stale) "
    "RETURNING recommendation_id"
)


class CreateRateLimitedError(Exception):
    """Jira answered Create issue itself with 429: not sent again on its own (not idempotent)."""

    def __init__(self, retry_after: int | None) -> None:
        super().__init__("rate_limited")
        self.retry_after = retry_after


def backoff(attempts: int, retry_after: int | None) -> float:
    """Seconds before the next try: exponential from ``BACKOFF_BASE_S``, with jitter, never
    sooner than Jira's ``Retry-After``."""
    wait = min(BACKOFF_BASE_S * 2 ** max(attempts - 1, 0), BACKOFF_MAX_S)
    jittered = wait * random.uniform(*JITTER)  # noqa: S311 - jitter, not a secret
    return float(max(jittered, retry_after or 0))


def recommendation_link(recommendation_id: uuid.UUID) -> str:
    return f"{get_settings().app_url.rstrip('/')}/recommendations/{recommendation_id}"


async def _prepare(
    s: AsyncSession, tenant_id: uuid.UUID, link: Any
) -> tuple[tokens.Connection, dict[str, Any]] | str:
    """The connection and the issue's fields, or why the issue cannot be sent."""
    conn = await tokens.read(s)
    if conn is None:
        return "not_connected"
    if conn.status != "connected":
        return "reconnect"
    if conn.cloud_id != link.cloud_id:
        return "site_changed"
    rec = (await s.execute(READ_RECOMMENDATION, {"id": link.recommendation_id})).one_or_none()
    if rec is None:
        return "not_found"
    currency = (
        await s.execute(REQUESTER_CURRENCY, {"t": tenant_id, "u": link.requested_by})
    ).scalar_one_or_none()
    today = datetime.now(UTC).date()
    money = await wording(s, tenant_id, as_view_currency(currency), today, today, today)
    view = words.issue_view(rec, money, recommendation_link(rec.id))
    description = adf.description(view)
    if adf.problems(description):
        return "bad_description"
    fields = {
        "project": {"id": link.project_id},
        "issuetype": {"id": link.issue_type_id},
        "summary": adf.summary(rec.title),
        "description": description,
    }
    return conn, fields


async def _create(token: str, cloud_id: str, fields: dict[str, Any]) -> Any:
    try:
        return await client.create_issue(token, cloud_id, fields)
    except client.JiraError as exc:
        if exc.kind == "rate_limited":
            raise CreateRateLimitedError(exc.retry_after) from None
        raise


async def _call(source: tokens.TokenSource, cloud_id: str, fields: dict[str, Any]) -> Any:
    try:
        return await _create(await source.access(), cloud_id, fields)
    except client.JiraError as exc:
        if exc.kind != "unauthorized":
            raise
    # 401: the token was not accepted, so nothing was created. Renew once and try again.
    return await _create(await source.access(force=True), cloud_id, fields)


async def _finish(tenant_id: uuid.UUID, link: Any, outcome: str, **values: Any) -> datetime | None:
    """Record the outcome (the audit row last). Returns when to try again, if queued again."""
    system = Actor(type="system")
    again: datetime | None = None
    async with get_sessionmaker()() as s, s.begin():
        await scope(s, tenant_id=tenant_id)
        rec_id = str(link.recommendation_id)
        if outcome == "created":
            done = (await s.execute(MARK_CREATED, {"id": link.id, **values})).one_or_none()
            if done is not None:
                await audit.record(
                    s,
                    tenant_id=tenant_id,
                    actor=system,
                    action="jira.issue_created",
                    target_type="recommendation",
                    target_id=rec_id,
                    after={"issueKey": values["key"], "site": link.site_url},
                )
        elif outcome == "queued":
            row = (await s.execute(REQUEUE, {"id": link.id, **values})).one_or_none()
            again = row.not_before if row is not None else None
        else:
            failed = {"id": link.id, "code": outcome, "wait": values.get("wait", 0)}
            done = (await s.execute(MARK_FAILED, failed)).one_or_none()
            if done is not None:
                await audit.record(
                    s,
                    tenant_id=tenant_id,
                    actor=system,
                    action="jira.issue_failed",
                    target_type="recommendation",
                    target_id=rec_id,
                    after={"code": outcome, "site": link.site_url},
                )
    return again


async def send(tenant_id: uuid.UUID, link_id: uuid.UUID) -> str:
    """One run for one link: ``created``, ``queued`` (again), a failure code, or ``skipped``
    (not queued, not due, or the feature is off)."""
    if not get_settings().jira_issues:
        return "skipped"
    # The claim commits on its own: whatever happens next, the row has left ``queued``.
    async with get_sessionmaker()() as s, s.begin():
        await scope(s, tenant_id=tenant_id)
        link = (await s.execute(CLAIM, {"id": link_id})).one_or_none()
    if link is None:
        return "skipped"
    prepared: tuple[tokens.Connection, dict[str, Any]] | str
    try:
        async with get_sessionmaker()() as s, s.begin():
            await scope(s, tenant_id=tenant_id)
            prepared = await _prepare(s, tenant_id, link)
    except Exception as exc:  # nothing was sent: a failure the page can name
        log.warning("jira issue %s not prepared (%s)", link.id, type(exc).__name__)
        prepared = "not_prepared"
    if isinstance(prepared, str):
        await _finish(tenant_id, link, prepared)
        return prepared
    conn, fields = prepared
    # No database connection is held from here until the outcome is written.
    source = tokens.TokenSource(conn, request=False)
    try:
        created = await _call(source, link.cloud_id, fields)
    except (tokens.ReconnectNeededError, tokens.TokenSealError):
        outcome = "reconnect"
    except CreateRateLimitedError as exc:
        # Retry-After is the earliest the person may ask again.
        await _finish(
            tenant_id, link, "rate_limited", wait=exc.retry_after or client.DEFAULT_RETRY_AFTER
        )
        return "rate_limited"
    except client.JiraError as exc:
        # Nothing was sent yet (a busy renewal, a connection that never opened, our own app
        # refused at renewal): try again later.
        if exc.kind in ("rate_limited", "unavailable", "misconfigured") and (
            link.attempts < MAX_ATTEMPTS
        ):
            wait = backoff(link.attempts, exc.retry_after)
            code = "rate_limited" if exc.kind == "rate_limited" else "unavailable"
            again = await _finish(tenant_id, link, "queued", code=code, wait=wait)
            if again is not None:
                await _queue(tenant_id, link.id, again)
            return "queued"
        outcome = {
            "refused": "jira_refused",
            "unauthorized": "jira_refused",
            "rate_limited": "rate_limited",
            "unavailable": "unavailable",
            "misconfigured": "unavailable",
        }.get(exc.kind, "unconfirmed")
        log.warning("jira issue %s not created: %s %s", link.id, exc.kind, exc.code)
    except Exception as exc:  # the request may have gone out: never send it again on its own
        log.warning("jira issue %s unconfirmed (%s)", link.id, type(exc).__name__)
        outcome = "unconfirmed"
    else:
        await _finish(
            tenant_id,
            link,
            "created",
            issue_id=created.id,
            key=created.key,
            url=f"{link.site_url}/browse/{created.key}",
        )
        return "created"
    await _finish(tenant_id, link, outcome)
    return outcome


# --- queueing ---------------------------------------------------------------------------------


async def _queue(tenant_id: uuid.UUID, link_id: uuid.UUID, at: datetime | None = None) -> None:
    """Queue a run (queue mode only: inline, the next request or the sweep runs it)."""
    if get_settings().jobs_mode != "queue":
        return
    from cloudoptics.platform.jobs import get_job_app

    app, lock, run_lock = get_job_app(), f"jira-issue:{link_id}", f"jira:{tenant_id}"
    t, link = str(tenant_id), str(link_id)
    if at is None:
        await defer_once(app, CREATE_TASK, lock, run_lock, tenant_id=t, link_id=link)
    else:
        # A run for later steps aside until due instead of holding the workspace's run lock.
        await defer_once(
            app,
            CREATE_TASK,
            lock,
            run_lock,
            schedule_at=at,
            lock_mode="mutex",
            tenant_id=t,
            link_id=link,
        )


async def start(tenant_id: uuid.UUID, link_id: uuid.UUID) -> None:
    """Send now (inline jobs) or queue it. Errors are logged with ids only."""
    try:
        if get_settings().jobs_mode == "inline":
            await send(tenant_id, link_id)
        else:
            await _queue(tenant_id, link_id)
    except Exception as exc:  # nobody awaits this: the sweep queues the row again
        log.warning("jira issue %s not started (%s)", link_id, type(exc).__name__)


# Runs started after a commit, kept so they are not garbage-collected mid-run and so tests can
# wait for them (``settle``).
_after_commit: set[asyncio.Task[Any]] = set()


def start_after_commit(session: AsyncSession, tenant_id: uuid.UUID, link_id: uuid.UUID) -> None:
    """``start`` once ``session``'s transaction commits (the outbox row is then visible to the
    job); nothing if it rolls back."""
    _after_commit_run(session, lambda: start(tenant_id, link_id))


def _after_commit_run(session: AsyncSession, run: Callable[[], Coroutine[Any, Any, None]]) -> None:
    root = session.sync_session.get_transaction()
    started = False

    def committed(_: Any) -> None:
        nonlocal started
        # after_commit also fires when a savepoint is released: wait for the outermost.
        if started or (root is not None and root.is_active):
            return
        started = True
        task = asyncio.get_running_loop().create_task(run())
        _after_commit.add(task)
        task.add_done_callback(_after_commit.discard)

    event.listen(session.sync_session, "after_commit", committed)


async def settle(timeout: float = 30) -> None:
    """Wait for the runs started after a commit (tests)."""
    async with asyncio.timeout(timeout):
        while _after_commit:
            await asyncio.gather(*list(_after_commit), return_exceptions=True)


# --- tasks --------------------------------------------------------------------------------------


@blueprint.task(name="jira.create_issue", queue=QUEUE, retry=0)
async def create_issue_task(tenant_id: str, link_id: str) -> str:
    return await send(uuid.UUID(tenant_id), uuid.UUID(link_id))


async def _fail_stale(tenant_id: uuid.UUID, link_id: uuid.UUID, stale_s: int) -> int:
    """A link left ``sending`` too long (the worker died mid-call): ``unconfirmed``."""
    async with get_sessionmaker()() as s, s.begin():
        await scope(s, tenant_id=tenant_id)
        row = (await s.execute(FAIL_STALE, {"id": link_id, "stale": stale_s})).one_or_none()
        if row is None:
            return 0
        await audit.record(
            s,
            tenant_id=tenant_id,
            actor=Actor(type="system"),
            action="jira.issue_failed",
            target_type="recommendation",
            target_id=str(row.recommendation_id),
            after={"code": "unconfirmed"},
        )
    return 1


async def sweep() -> dict[str, int]:
    """Queue the due links again (a lost queue entry, a wait that ended) and mark the links
    left ``sending`` too long ``unconfirmed``."""
    if not get_settings().jira_issues:
        return {"queued": 0, "unconfirmed": 0}
    stale_s = int(STALE_SENDING.total_seconds())
    async with get_sessionmaker()() as s, s.begin():
        await scheduler_scope(s)
        due = (await s.execute(DUE_LINKS)).all()
        stale = (await s.execute(STALE_LINKS, {"stale": stale_s})).all()
    unconfirmed = 0
    for tenant_id, link_id in stale:
        try:
            unconfirmed += await _fail_stale(tenant_id, link_id, stale_s)
        except Exception as exc:
            log.warning("jira issue %s not swept (%s)", link_id, type(exc).__name__)
    for tenant_id, link_id in due:
        # One link that cannot be sent or queued never stops the others.
        try:
            if get_settings().jobs_mode == "inline":
                await send(tenant_id, link_id)
            else:
                await _queue(tenant_id, link_id)
        except Exception as exc:
            log.warning("jira issue %s not swept (%s)", link_id, type(exc).__name__)
    return {"queued": len(due), "unconfirmed": unconfirmed}


@blueprint.periodic(cron="*/5 * * * *")
@blueprint.task(name="jira.sweep", queue=QUEUE, queueing_lock="jira.sweep")
async def sweep_task(timestamp: int) -> dict[str, int]:
    return await sweep()
