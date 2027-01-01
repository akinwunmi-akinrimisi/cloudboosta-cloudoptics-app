"""Stale manual exchange rates (ADR-010; PRD FR-FX-06 "days since update", FR-FX-07 "alert the
rate owner if a currency's rate is more than 3 working days old").

- Each currency and basis (official, market) with a manual rate in force is judged on its own:
  a fresh official rate does not hide a stale market rate, whose readers lose their rate.
- The rate in force is the lookup's own (``fx.service.manual_in_force``): the newest effective
  date on or before today, then the newest entry. A rate dated after today is not in force yet,
  so it neither makes a rate fresh nor is listed.
- Its age is the number of working days (Monday to Friday) after that rate's effective date, up
  to and including today, both in Lagos (``Africa/Lagos``). Public holidays are not taken out: a
  holiday counts as a working day, so the alert comes a day early rather than late.
- It is stale when its age is more than ``STALE_AFTER`` (3).
- Feed rates never count. A currency that never had a manual rate is already shown as estimated
  (FR-FX-02) from the reference feed.
- ``fx.stale_alert`` runs each working day at 08:15 Lagos time. With ``fx_stale_alerts`` on and
  at least one rate stale, it emails each rate owner (``fx_rate_owners``) separately, so one bad
  address cannot block the others, then writes one platform audit row, ``fx_rate.stale_alert``.
  The sends stop after ``SEND_BUDGET_S``, inside the job's time limit, so the row is always
  written for what went.
  Off, or nothing stale: nothing is sent and nothing written. The email names currencies, bases,
  dates and ages only: no workspace data.
"""

from __future__ import annotations

import html
import logging
import time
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
from cloudoptics.fx import service
from cloudoptics.notifications.email import Email, attempt
from cloudoptics.platform.db import get_sessionmaker
from cloudoptics.platform.logs import OwnWords
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

blueprint = procrastinate.Blueprint()

#: Where the rate owner works: "today" and the weekend are Lagos's (no daylight saving, UTC+1).
LAGOS = ZoneInfo("Africa/Lagos")
#: A rate more than this many working days old is stale (ADR-010).
STALE_AFTER = 3
#: Monday to Friday (``date.weekday``: Monday is 0).
WORKING_DAYS = 5

#: Each currency and basis with a manual rate in force on ``today``. Reference-feed rows never
#: count (a feed rate is not the owner's update); a rate dated after today is not in force yet.
IN_FORCE = text(
    "SELECT DISTINCT currency, basis FROM fx_rate "
    "WHERE source = 'manual' AND rate_date <= :today ORDER BY currency, basis"
)
#: Each currency and basis whose manual rates are all dated after ``today``: none in force yet.
FUTURE_ONLY = text(
    "SELECT count(*) FROM (SELECT 1 FROM fx_rate WHERE source = 'manual' "
    "GROUP BY currency, basis HAVING min(rate_date) > :today) AS planned"
)
#: The alert stops sending after this many seconds, well inside its job time limit
#: (``platform.jobs.TASK_TIMEOUTS``, 5 minutes), so the loop always ends with its audit row: one
#: more send (8 s at most) and the audit write still fit. At 8 s a send, about 30 owners.
SEND_BUDGET_S = 4 * 60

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
    """Every currency and basis with a manual rate in force on ``today``: that rate and its age,
    by currency, then basis."""
    out = []
    gone = 0
    for pair in (await session.execute(IN_FORCE, {"today": today})).all():
        currency = pair.currency.strip()
        row = await service.manual_in_force(session, currency, today, pair.basis)
        if row is None:
            # IN_FORCE saw a rate on or before today; it can only be gone if deleted in between
            # (nothing in the app deletes a rate). Skipped, and counted in the log.
            gone += 1
            continue
        days = working_days_since(row.rate_date, today)
        out.append(
            RateAge(
                currency=currency,
                rate=Decimal(row.rate),
                rate_date=row.rate_date,
                basis=row.basis,
                working_days=days,
                stale=is_stale(days),
            )
        )
    if gone:
        log.warning("fx rates for %s: %d currency and basis rates gone between reads", today, gone)
    return out


async def future_only(session: AsyncSession, today: date) -> int:
    """How many currency and basis pairs have manual rates, all dated after ``today``."""
    return int((await session.execute(FUTURE_ONLY, {"today": today})).scalar_one())


def _line(r: RateAge) -> str:
    return (
        f"{r.currency} {r.basis}: last rate effective {r.rate_date:%a %d %b %Y}, "
        f"{r.working_days} working days old"
    )


def stale_email(stale: list[RateAge], to: list[str], app_url: str) -> Email:
    """The alert listing every stale rate: its currency and basis, the date it took effect and
    its age, and the staff page's address. Nothing about any workspace."""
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


class StaleAlertNotSentError(OwnWords, Exception):
    """The mailer took the alert for nobody, and certainly so (a refusal, or no connection made;
    ``email.attempt``): no audit row is written and the job tries again. An email whose outcome
    is unknown may have gone, so it never makes the job try again, nor does an address Postmark
    refuses as inactive (406), which a try again cannot change (ADR-038 §8). Its message (the
    date and "sent to nobody") is logged with the type (docs/11g RB-27 quotes it)."""


@dataclass(frozen=True)
class Alerted:
    status: Literal["off", "weekend", "fresh", "no_recipient", "sent"]
    stale: tuple[RateAge, ...] = ()
    #: Emails the mailer took, one per recipient.
    sent: int = 0


def _audited(r: RateAge) -> dict[str, Any]:
    return {
        "currency": r.currency,
        "basis": r.basis,
        "rate_date": r.rate_date,
        "working_days": r.working_days,
    }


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
    # One email per recipient, so an inactive or mistyped address cannot block the others. No
    # database connection is held while they go (ADR-029 §8); ``attempt`` logs a failure with the
    # error's type only, never the address or the provider's words.
    sent, unsure, refused = 0, False, False
    deadline = time.monotonic() + SEND_BUDGET_S
    for tried, address in enumerate(to, start=1):
        email = stale_email(list(stale), [address], settings.app_url)
        status, _ = await attempt(email, what="fx stale-rate", ref=today)
        sent += status == "sent"
        unsure, refused = unsure or status == "unknown", refused or status == "failed"
        if tried < len(to) and time.monotonic() >= deadline:
            # Out of time: stop here and record what went (those not tried wait for the next
            # working day), rather than be cut off by the job's time limit with no audit row.
            log.warning(
                "fx stale-rate alert for %s: out of time after %d of %d emails",
                today,
                tried,
                len(to),
            )
            break
    if not sent and refused and not unsure:
        raise StaleAlertNotSentError(f"fx stale-rate alert for {today} sent to nobody")
    if sent < len(to):
        # Those that went are not sent again: the others wait for the next working day.
        log.warning("fx stale-rate alert for %s: %d of %d emails sent", today, sent, len(to))
    # After the sends, in its own short transaction (the audit chain takes an advisory lock).
    async with maker() as session, session.begin():
        await audit.record(
            session,
            tenant_id=None,
            actor=Actor(type="system"),
            action="fx_rate.stale_alert",
            target_type="fx_rate",
            target_id=today.isoformat(),
            after={"rates": [_audited(r) for r in stale], "recipients": len(to), "sent": sent},
        )
    return Alerted("sent", stale, sent)


# 08:15 in Lagos, Monday to Friday: the cron is read in its own time zone (``tzinfo``).
# Procrastinate defers each scheduled time once, whatever the number of workers (a unique row per
# task, periodic id and time); a time more than 10 minutes late is skipped, and the next working
# day's run alerts again for a rate still stale. When no recipient's email certainly went
# (``StaleAlertNotSentError``), the job is tried twice more, 10 minutes apart; any other failure,
# and an email whose outcome is unknown, waits for the next working day (it may follow a sent
# email).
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
