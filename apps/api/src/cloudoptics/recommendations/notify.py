"""Email the member a recommendation is assigned to (PRD US-5.1).

One email per assignment (a bulk assignment sends one email listing them all), never to
someone who assigned it to themselves. Assignment emails are part of the workflow, so
they are not among the optional emails a member can turn off. At most once
(``notifications.once``, ADR-038 §8): its line is claimed before Postmark is called, so the
job's retry never sends it again; a failed send is not tried again (as before).
"""

from __future__ import annotations

import html
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.fx import shown as fx_shown
from cloudoptics.fx import view as fx_view
from cloudoptics.fx.view import Wording, as_view_currency, wording
from cloudoptics.notifications import once
from cloudoptics.notifications.email import Email
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings
from cloudoptics.providers.naming import where

MAX_LISTED = 20


def assignment_email(
    by: str, recs: Sequence[Any], app_url: str, words: Wording | None = None
) -> tuple[str, str, str]:
    """Subject, text and HTML; monthly savings in the assignee's currency at today's rate
    (PRD v2 CUR AC5, AC7)."""
    base = app_url.rstrip("/")
    n = len(recs)
    subject = (
        f"{by} assigned you a recommendation: {recs[0].title}"
        if n == 1
        else f"{by} assigned you {n} recommendations"
    )
    shown = recs[:MAX_LISTED]
    lines = [f"{by} assigned you {'this recommendation' if n == 1 else 'these recommendations'}"
             " in Cloudoptics:", ""]  # fmt: skip
    items = []
    for r in shown:
        link = f"{base}/recommendations/{r.id}"
        usd = r.savings_usd_month
        saving = f"{words.latest(usd) if words else fx_shown.usd(usd).words()} a month"
        lines.append(f"- {r.title} ({saving}): {link}")
        items.append(
            f'<li><a href="{html.escape(link)}">{html.escape(r.title)}</a> '
            f"({html.escape(saving)})</li>"
        )
    if n > len(shown):
        lines.append(f"... and {n - len(shown)} more: {base}/recommendations")
        items.append(f"<li>and {n - len(shown)} more</li>")
    # "in AWS", "in Azure", or "in your cloud accounts" for recommendations across clouds.
    cloud = where(getattr(r, "provider", None) for r in recs)
    basis = fx_view.footer(words)
    lines += [
        "",
        f"Mark each one done when the change is made; Cloudoptics then checks it in {cloud}.",
        "",
        basis,
    ]
    body = (
        f"<p>{html.escape(by)} assigned you "
        f"{'this recommendation' if n == 1 else 'these recommendations'} in Cloudoptics:</p>"
        f"<ul>{''.join(items)}</ul><p>Mark each one done when the change is made; Cloudoptics "
        f"then checks it in {html.escape(cloud)}.</p><p><small>{html.escape(basis)}</small></p>"
    )
    return subject, "\n".join(lines), body


KIND = "recommendation_assigned"
EXISTS = text("SELECT 1 FROM notification WHERE dedupe_key = :k")


async def prepare_assignment(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    assignee_id: uuid.UUID,
    actor_id: uuid.UUID,
    recommendation_ids: list[uuid.UUID],
    key: str,
) -> once.Outgoing | None:
    """The assignee's email, inside a tenant-scoped transaction; None when there is none to
    send (self-assigned, already sent or tried, nothing assigned any more). Sends nothing."""
    if assignee_id == actor_id or not recommendation_ids:
        return None
    dedupe = f"assigned:{key}"
    if (await session.execute(EXISTS, {"k": dedupe})).first():
        return None
    people = {
        r.id: r
        for r in await session.execute(
            text(
                "SELECT u.id, u.email, u.currency, "
                "coalesce(u.display_name, u.email::text) AS name "
                "FROM app_user u JOIN membership m ON m.user_id = u.id AND m.tenant_id = :t "
                "WHERE u.id = ANY(:ids)"
            ),
            {"t": tenant_id, "ids": [assignee_id, actor_id]},
        )
    }
    recs = (
        await session.execute(
            text(
                "SELECT id, title, savings_usd_month, provider FROM recommendation "
                "WHERE id = ANY(:ids) "
                "AND assignee_id = :a ORDER BY priority_score DESC, id"
            ),
            {"ids": recommendation_ids, "a": assignee_id},
        )
    ).all()
    assignee = people.get(assignee_id)
    if assignee is None or not recs:
        return None
    by = people[actor_id].name if actor_id in people else "A teammate"
    today = datetime.now(UTC).date()
    words = await wording(
        session, tenant_id, as_view_currency(assignee.currency), today, today, today
    )
    subject, body_text, body_html = assignment_email(by, recs, get_settings().app_url, words)
    return once.Outgoing(
        [once.Line(KIND, dedupe)],
        [Email([assignee.email.lower()], subject, body_text, body_html, tag="assignment")],
    )


async def send_assignment_email(
    tenant_id: uuid.UUID,
    assignee_id: uuid.UUID,
    actor_id: uuid.UUID,
    recommendation_ids: list[uuid.UUID],
    key: str,
) -> str:
    """Its own short transactions, none held while the email goes. Returns sent, failed,
    unknown, inactive or skipped."""
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tenant_id)
        out = await prepare_assignment(
            session, tenant_id, assignee_id, actor_id, recommendation_ids, key
        )
    result = await once.send_outgoing(
        tenant_id, out, what="assignment", ref=f"for tenant {tenant_id}", again=False
    )
    return "skipped" if result is None else result.outcome
