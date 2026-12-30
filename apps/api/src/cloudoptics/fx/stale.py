"""Stale manual exchange rates (ADR-010; PRD FR-FX-06 "days since update", FR-FX-07 "alert the
rate owner if a currency's rate is more than 3 working days old").

- A currency's age is the number of working days (Monday to Friday) after the effective date of
  its latest manual rate, up to and including today, both in Lagos (``Africa/Lagos``). A rate
  effective today or later is 0 days old. Public holidays are not taken out: a holiday counts as
  a working day, so the alert comes a day early rather than late.
- A currency is stale when its age is more than ``STALE_AFTER`` (3).
- Only currencies with at least one manual rate are counted. One that never had one is already
  shown as estimated (FR-FX-02) from the reference feed.
- ``fx.stale_alert`` runs each working day at 08:15 Lagos time. With ``fx_stale_alerts`` on and
  at least one currency stale, it sends one email to the rate owners (``fx_rate_owners``), then
  writes one platform audit row, ``fx_rate.stale_alert``. Off, or nothing stale: nothing is sent
  and nothing written. The email names currencies, dates and ages only: no workspace data.
"""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo

import procrastinate
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.audit import log as audit
from cloudoptics.audit.log import Actor
from cloudoptics.notifications.email import Email, deliver
from cloudoptics.platform.db import get_sessionmaker
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

blueprint = procrastinate.Blueprint()

#: Where the rate owner works: "today" and the weekend are Lagos's (no daylight saving, UTC+1).
LAGOS = ZoneInfo("Africa/Lagos")
#: A rate more than this many working days old is stale (ADR-010).
STALE_AFTER = 3
#: Monday to Friday (``date.weekday``: Monday is 0).
WORKING_DAYS = 5

#: Each currency's latest manual rate, either basis: the newest effective date, then the newest
#: entry. Reference-feed rows never count (a feed rate is not the owner's update).
LATEST_MANUAL = text(
    "SELECT DISTINCT ON (currency) currency, rate, rate_date, basis FROM fx_rate "
    "WHERE source = 'manual' ORDER BY currency, rate_date DESC, created_at DESC"
)

ALERT_SUBJECT = "Exchange rates more than 3 working days old"
ALERT_TAG = "fx-stale-rates"
STAFF_PAGE = "/staff/rates"


def lagos_today(now: datetime) -> date:
    """The date in Lagos at ``now`` (timezone-aware): 23:30 UTC is already the next day there."""
    return now.astimezone(LAGOS).date()


def working_days_since(effective: date, today: date) -> int:
    """Working days (Monday to Friday) after ``effective`` up to and including ``today``; 0 when
    the rate is effective today or later. A Friday rate is 1 day old on Monday."""
    if effective >= today:
        return 0
    weeks, rest = divmod((today - effective).days, 7)
    days = weeks * WORKING_DAYS
    start = effective + timedelta(days=weeks * 7)
    for step in range(1, rest + 1):
        if (start + timedelta(days=step)).weekday() < WORKING_DAYS:
            days += 1
    return days


def is_stale(working_days: int) -> bool:
    return working_days > STALE_AFTER


@dataclass(frozen=True)
class RateAge:
    currency: str
    rate: Decimal
    rate_date: date
    basis: Literal["official", "market"]
    working_days: int
    stale: bool


async def ages(session: AsyncSession, today: date) -> list[RateAge]:
    """Every currency with a manual rate, its latest rate and that rate's age, by currency."""
    out = []
    for row in await session.execute(LATEST_MANUAL):
        days = working_days_since(row.rate_date, today)
        out.append(
            RateAge(
                currency=row.currency.strip(),
                rate=Decimal(row.rate),
                rate_date=row.rate_date,
                basis=row.basis,
                working_days=days,
                stale=is_stale(days),
            )
        )
    return out


def _line(r: RateAge) -> str:
    return (
        f"{r.currency}: last rate effective {r.rate_date:%a %d %b %Y}, "
        f"{r.working_days} working days old"
    )


def stale_email(stale: list[RateAge], to: list[str], app_url: str) -> Email:
    """One email for every stale currency: its code, the last rate's date and its age, and the
    staff page's address. Nothing about any workspace."""
    url = f"{app_url.rstrip('/')}{STAFF_PAGE}"
    intro = (
        f"These exchange rates are more than {STALE_AFTER} working days old (Monday to Friday, "
        "Lagos time). Set a new rate for each on the staff Exchange rates page."
    )
    lines = [_line(r) for r in stale]
    safe = html.escape(url, quote=True)
    items = "".join(f"<li>{html.escape(line)}</li>" for line in lines)
    return Email(
        to=to,
        subject=ALERT_SUBJECT,
        text="\n".join([intro, "", *lines, "", url]),
        html=f'<p>{html.escape(intro)}</p><ul>{items}</ul><p><a href="{safe}">{safe}</a></p>',
        tag=ALERT_TAG,
    )


class StaleAlertNotSentError(Exception):
    """The mailer did not take the alert: no audit row is written and the job tries again."""


@dataclass(frozen=True)
class Alerted:
    status: Literal["off", "weekend", "fresh", "no_recipient", "sent"]
    stale: tuple[RateAge, ...] = ()


def _audited(r: RateAge) -> dict[str, Any]:
    return {"currency": r.currency, "rate_date": r.rate_date, "working_days": r.working_days}


async def run(now: datetime) -> Alerted:
    """One working day's check. Off (``fx_stale_alerts``): nothing read, sent or written."""
    settings = get_settings()
    if not settings.fx_stale_alerts:
        return Alerted("off")
    today = lagos_today(now)
    if today.weekday() >= WORKING_DAYS:
        return Alerted("weekend")
    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        stale = tuple(r for r in await ages(session, today) if r.stale)
    if not stale:
        return Alerted("fresh")
    to = sorted(settings.fx_rate_owners)
    if not to:
        log.warning("fx stale-rate alert for %s: no rate owner or staff address to email", today)
        return Alerted("no_recipient", stale)
    # No database connection is held while the email goes (ADR-029 §8).
    status, _ = await deliver(
        stale_email(list(stale), to, settings.app_url), what="fx stale-rate", ref=today
    )
    if status != "sent":
        # The error can hold an address (Postmark's words): the job says only that it failed.
        raise StaleAlertNotSentError(f"fx stale-rate alert for {today} not sent")
    # After the send, in its own short transaction (the audit chain takes an advisory lock).
    async with maker() as session, session.begin():
        await audit.record(
            session,
            tenant_id=None,
            actor=Actor(type="system"),
            action="fx_rate.stale_alert",
            target_type="fx_rate",
            target_id=today.isoformat(),
            after={"currencies": [_audited(r) for r in stale], "recipients": len(to)},
        )
    return Alerted("sent", stale)


# 08:15 in Lagos, Monday to Friday: the cron is read in its own time zone (``tzinfo``).
# Procrastinate defers each scheduled time once, whatever the number of workers (a unique row per
# task, periodic id and time); a time more than 10 minutes late is skipped, and the next working
# day's run alerts again for a rate still stale. A mail failure is tried twice more, 10 minutes
# apart; any other failure waits for the next working day (it may follow a sent email).
@blueprint.periodic(cron="15 8 * * 1-5", tzinfo="Africa/Lagos")
@blueprint.task(
    name="fx.stale_alert",
    queue="notifications",
    queueing_lock="fx.stale_alert",
    retry=procrastinate.RetryStrategy(
        max_attempts=2, wait=600, retry_exceptions={StaleAlertNotSentError}
    ),
)
async def stale_alert(timestamp: int) -> str:
    return (await run(datetime.now(UTC))).status
