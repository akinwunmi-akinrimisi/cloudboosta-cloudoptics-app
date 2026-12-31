"""Connection alerts (PRD FR-NOT-02 "connection failure"): email the workspace admins when
a connection that was working gets worse.

An alert goes out when a validation moves a connection's health from healthy to degraded
or failed, or from degraded to failed; never for a connection that has not yet worked
(the admin is setting it up and sees the result on screen). At most one email per
connection, health and day (FR-NOT-04), sent at most once (``notifications.once``, ADR-038
§8): its line is claimed before Postmark is called, so a job's retry or a stalled job's second
run never sends it again. A failed send is not tried again (as before), nor is one whose
outcome is unknown.
"""

from __future__ import annotations

import html
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.notifications import once
from cloudoptics.notifications.email import Email
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.ids import uuid7
from cloudoptics.platform.settings import get_settings
from cloudoptics.providers.naming import connection_label, provider_label

log = logging.getLogger(__name__)

RANK = {"healthy": 0, "degraded": 1, "failed": 2}


def should_alert(previous: str | None, current: str) -> bool:
    if previous is None or previous not in RANK or current not in RANK:
        return False
    return RANK[current] > RANK[previous]


def connection_email(conn: Any, checks: list[dict[str, Any]], app_url: str) -> tuple[str, str, str]:
    """Subject, text and HTML for a connection that stopped working."""
    provider = getattr(conn, "provider", None)
    account = conn.aws_account_id.strip()
    # "AWS account 123456789012", "Azure subscription …", "DigitalOcean team …".
    what = connection_label(provider, account, getattr(conn, "account_type", None))
    worse = "has stopped working" if conn.health == "failed" else "needs attention"
    subject = f"Action needed: your {provider_label(provider)} connection {account} {worse}"
    # The map role is optional: its check never counts against the connection (S4).
    problems = [
        c
        for c in checks
        if c.get("status") in ("error", "warning", "failed") and c.get("id") != "map_role"
    ]
    link = f"{app_url.rstrip('/')}/settings/connections"
    lines = [
        f"Cloudoptics can no longer fully read {what}.",
        "",
        *[f"- {c.get('label')}: {c.get('hint') or c.get('message')}" for c in problems],
        "",
        "Until this is fixed, costs and recommendations for this account may be out of date.",
        f"Review the connection and run the check again: {link}",
    ]
    items = "".join(
        f"<li><strong>{html.escape(str(c.get('label')))}</strong>: "
        f"{html.escape(str(c.get('hint') or c.get('message')))}</li>"
        for c in problems
    )
    body = (
        f"<p>Cloudoptics can no longer fully read {html.escape(what.removesuffix(account))}"
        f"<strong>{html.escape(account)}</strong>.</p>{f'<ul>{items}</ul>' if items else ''}"
        "<p>Until this is fixed, costs and recommendations for this account may be out of "
        f'date.</p><p><a href="{html.escape(link)}">Review the connection</a> and run the '
        "check again.</p>"
    )
    return subject, "\n".join(lines), body


KIND = "connection_alert"
EXISTS = text("SELECT 1 FROM notification WHERE dedupe_key = :k")
CONNECTION = text(
    "SELECT provider_account_id AS aws_account_id, provider, account_type, health, "
    "permission_checks FROM cloud_connection WHERE id = :c"
)
ADMINS = text(
    "SELECT u.email FROM membership m JOIN app_user u ON u.id = m.user_id "
    "WHERE m.tenant_id = :t AND m.role = 'admin' ORDER BY u.email"
)
NO_RECIPIENT = text(
    "INSERT INTO notification (id, tenant_id, kind, dedupe_key, recipients, subject, status) "
    "VALUES (:id, :t, 'connection_alert', :k, '{}', :subject, 'skipped') "
    "ON CONFLICT (tenant_id, dedupe_key) DO NOTHING"
)


@dataclass(frozen=True)
class Alert:
    line: once.Line
    email: Email
    connection_id: uuid.UUID


async def prepare(
    session: AsyncSession, tenant_id: uuid.UUID, connection_id: uuid.UUID
) -> Alert | None:
    """The alert due for the connection, inside a tenant-scoped transaction: None when its
    health is fine, it was alerted (or tried) today for that health, or there is no admin to
    email (then its line is written ``skipped``). Sends nothing."""
    conn = (await session.execute(CONNECTION, {"c": connection_id})).one_or_none()
    if conn is None or conn.health not in ("degraded", "failed"):
        return None
    today = datetime.now(UTC).date().isoformat()
    key = f"connection:{connection_id}:{conn.health}:{today}"
    if (await session.execute(EXISTS, {"k": key})).first():
        return None
    recipients = [r.email for r in await session.execute(ADMINS, {"t": tenant_id})]
    subject, body_text, body_html = connection_email(
        conn, conn.permission_checks or [], get_settings().app_url
    )
    if not recipients:
        await session.execute(
            NO_RECIPIENT, {"id": uuid7(), "t": tenant_id, "k": key, "subject": subject}
        )
        return None
    return Alert(
        once.Line(KIND, key),
        Email(recipients, subject, body_text, body_html, tag="connection-alert"),
        connection_id,
    )


async def send(tenant_id: uuid.UUID, alert: Alert) -> str:
    """Send a prepared alert once (``once.send``, its own transactions; none held while it
    goes): its outcome, or ``skipped`` when another run had claimed it. A failed one is not
    claimed again (``again=False``), as before."""
    result = await once.send(
        tenant_id,
        [alert.line],
        [alert.email],
        what="connection alert",
        ref=alert.connection_id,
        again=False,
    )
    return "skipped" if result is None else result.outcome


async def send_connection_alert(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> str:
    """Alert the admins if the connection's health is worse than fine and nobody was told
    today. Its own short transactions. Returns sent, failed, unknown, inactive or skipped."""
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        alert = await prepare(session, tenant_id, connection_id)
    return "skipped" if alert is None else await send(tenant_id, alert)


def after_commit(session: AsyncSession, tenant_id: uuid.UUID, connection_id: uuid.UUID) -> None:
    """``send_connection_alert`` once the caller's transaction has committed (inline jobs, in a
    request: the worse health it saw is committed by then; ``db.after_commit``)."""
    from cloudoptics.platform import db

    async def work(_: AsyncSession) -> None:
        await send_connection_alert(tenant_id, connection_id)

    db.after_commit(session, work, ids=f"connection {connection_id}, tenant {tenant_id}")
