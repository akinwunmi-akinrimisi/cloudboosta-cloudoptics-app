"""Credits runway (PRD US-2.4, FR-ANA-11), sharper for PRD v2 CRD (ADR-030).

- Burn: the average daily credits applied over the last 30 days of bills (fewer when the
  bills start later), from ``Credit`` lines. AWS refunds arrive there too (CUR 2.0 maps the line
  item type ``Refund`` to the charge category ``Credit``, and ``cost_daily`` does not keep them
  apart), so a refund counts as credits used: the runway errs short, never long.
- Balance: the newest one an admin entered from the billing console, as one total or as each
  credit with its own expiry date (``balance.credits``).
- Remaining, run-out date and what expires unused: ``credits.runout``. The days since the
  balance are replayed credit by credit (soonest expiry first; an AWS credit covers its whole
  expiry month), then the burn carries on from the latest day of bills. The run-out date is the
  last day the credits fully cover.
- Days left count from ``today``, not from the latest bills.
- Spend after credits: the average daily spend before credits over the same days, for a
  30-day month (kept for the monthly report; the first full month's bill is ``credits.cliff``).

Status: ``ending_soon`` with 90 days or fewer left (shown as a warning, in the weekly digest,
the monthly report and the alerts); ``used_up`` once the credits entered are gone and the bills
show no more applied; ``balance_outdated`` when the bills show more credits applied since the
balance than it held (credits were added since it was read): enter it again;
``expiry_unknown`` instead of ``ok`` when a credit has no expiry date (a v1 balance: the API now
requires it, as every AWS credit has one). Such credits may end sooner than the burn says, so
the date is the latest they could last (``expiry_unknown`` is set on every status), and they
are never read as safe.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.credits import runout
from cloudoptics.ingestion.queries import credit_days, data_range
from cloudoptics.providers import naming

BURN_DAYS = 30
WARN_DAYS = 90
Status = Literal[
    "no_credits", "no_balance", "ok", "ending_soon", "used_up", "balance_outdated",
    "expiry_unknown",
]  # fmt: skip

LATEST_BALANCE = text(
    "SELECT b.amount_usd, b.as_of, b.expires_on, b.note, b.created_at, b.parts, "
    "coalesce(u.display_name, u.email) AS entered_by FROM credit_balance b "
    "LEFT JOIN app_user u ON u.id = b.entered_by "
    "ORDER BY b.created_at DESC LIMIT 1"
)


@dataclass(frozen=True)
class Balance:
    amount_usd: float
    as_of: date
    expires_on: date | None
    note: str | None
    entered_by: str | None
    created_at: Any
    #: Each credit entered; one (the total and its expiry) when entered as a total.
    credits: tuple[runout.Credit, ...] = ()


@dataclass(frozen=True)
class Runway:
    status: Status
    data_through: date | None
    applied_month_usd: float
    burn_usd_day: float
    burn_days: int
    spend_before_credits_usd_month: float
    balance: Balance | None
    used_since_balance_usd: float | None
    remaining_usd: float | None
    days_left: int | None
    #: The run-out date: the last day the credits fully cover (or covered, once gone).
    depletion_date: date | None
    expires_first: bool  # the credits end by expiring, not by being used up
    daily: list[tuple[date, float]]  # credits applied per day, last 30 days
    #: ``applied_month_usd`` and ``used_since_balance_usd`` by day, exact, so each converts
    #: day by day (CUR AC7).
    month_days: dict[date, Decimal] = field(default_factory=dict)
    since_balance_days: dict[date, Decimal] = field(default_factory=dict)
    #: What expires unused at this burn (USD), exact.
    expiring_unused: Decimal = Decimal(0)
    #: The burn and what is left, exact, for the reader's currency at today's rate.
    burn_exact: Decimal = Decimal(0)
    remaining_exact: Decimal | None = None
    #: A credit has no expiry date (a v1 balance): the run-out date may be earlier.
    expiry_unknown: bool = False

    @property
    def expiring_unused_usd(self) -> float:
        return float(round(self.expiring_unused, 2))


def _parts(row: Any) -> tuple[runout.Credit, ...]:
    if row.parts:
        raw = row.parts if isinstance(row.parts, list) else json.loads(row.parts)
        return tuple(
            runout.Credit(
                Decimal(str(p["amountUsd"])),
                date.fromisoformat(p["expiresOn"]) if p.get("expiresOn") else None,
            )
            for p in raw
        )
    return (runout.Credit(Decimal(row.amount_usd), row.expires_on),)


async def latest_balance(session: AsyncSession) -> Balance | None:
    row = (await session.execute(LATEST_BALANCE)).one_or_none()
    if row is None:
        return None
    return Balance(
        float(row.amount_usd),
        row.as_of,
        row.expires_on,
        row.note,
        row.entered_by,
        row.created_at,
        _parts(row),
    )


def _money(value: Decimal) -> float:
    return float(round(value, 2))


async def runway(session: AsyncSession, today: date) -> Runway:
    """Inside a tenant-scoped transaction."""
    balance = await latest_balance(session)
    span = await data_range(session, today)
    if span is None:
        entered = None if balance is None else Decimal(str(balance.amount_usd))
        return Runway(
            "no_balance" if balance else "no_credits", None, 0.0, 0.0, 0, 0.0, balance,
            None, balance.amount_usd if balance else None, None, None, False, [],
            remaining_exact=entered,
        )  # fmt: skip
    first, last = span
    window_start = max(first, last - timedelta(days=BURN_DAYS - 1))
    since = min(window_start, balance.as_of + timedelta(days=1)) if balance else window_start
    days = await credit_days(session, min(since, last.replace(day=1)), last)
    window = [d for d in days if d.usage_date >= window_start]
    covered = (last - window_start).days + 1
    burn = sum((Decimal(str(d.credits)) for d in window), Decimal(0)) / covered
    spend_month = sum(d.spend for d in window) / covered * 30
    applied_month = sum(d.credits for d in days if d.usage_date >= last.replace(day=1))
    by_day = {d.usage_date: d.credits for d in window}
    daily = [
        (day, round(by_day.get(day, 0.0), 2))
        for day in (window_start + timedelta(days=i) for i in range(covered))
    ]

    used = remaining = None
    days_left = depletion = None
    expires_first = False
    unused = Decimal(0)
    since_balance: dict[date, Decimal] = {}
    outdated = False
    if balance is not None:
        since_balance = {
            d.usage_date: Decimal(str(d.credits)) for d in days if d.usage_date > balance.as_of
        }
        credits = balance.credits
        # The expiry month rule is AWS's (Promotional Credit Terms §9); with another cloud
        # connected, credits end on the date entered until Phase 7 checks their rules.
        whole_month = all(p == "aws" for p in await naming.workspace_providers(session))
        left = runout.left_after(credits, balance.as_of, last, since_balance, whole_month)
        used = sum(since_balance.values(), Decimal(0))
        remaining = left.total
        outdated = runout.outdated(left, credits)
        if not outdated:
            end = runout.run_out(left, burn, max(last, balance.as_of))
            depletion, expires_first, unused = end.on, end.expires_first, end.expiring_unused
            days_left = runout.days_left(depletion, today)

    unknown = balance is not None and any(c.expires_on is None for c in balance.credits)
    status: Status
    if balance is None:
        status = "no_balance" if burn > runout.NOTHING or applied_month > 0.005 else "no_credits"
    elif outdated:
        status = "balance_outdated"
    elif remaining is not None and remaining <= runout.NOTHING:
        status = "used_up"
        days_left = 0
    elif days_left is not None and days_left <= WARN_DAYS:
        status = "ending_soon"
    else:
        status = "expiry_unknown" if unknown else "ok"
    return Runway(
        status=status,
        data_through=last,
        applied_month_usd=round(applied_month, 2),
        burn_usd_day=_money(burn),
        burn_days=covered,
        spend_before_credits_usd_month=round(spend_month, 2),
        balance=balance,
        used_since_balance_usd=None if used is None else _money(used),
        remaining_usd=None if remaining is None else _money(remaining),
        days_left=days_left,
        depletion_date=depletion,
        expires_first=expires_first,
        daily=daily,
        month_days={
            d.usage_date: Decimal(str(d.credits))
            for d in days
            if d.usage_date >= last.replace(day=1)
        },
        since_balance_days=since_balance,
        expiring_unused=unused,
        burn_exact=burn,
        remaining_exact=remaining,
        expiry_unknown=unknown,
    )


def describe(
    r: Runway, money: Callable[[Decimal | float], str], *, with_bill: bool = True
) -> str | None:
    """One sentence about the runway for the digest and the monthly report, or ``None``
    without credits. Amounts are the exact ones, so ``money`` rounds once (CUR AC7).
    ``with_bill`` False: the caller gives the first full month's bill (the digest), so this
    gives no other figure for it."""
    if r.status == "no_credits":
        return None
    after = f"the bill is then about {money(r.spend_before_credits_usd_month)} a month"
    left = money(r.remaining_exact if r.remaining_exact is not None else Decimal(0))
    if r.status == "no_balance":
        return (
            f"{money(r.applied_month_usd)} of credits applied this month. Enter the remaining "
            "balance from your provider's billing console (Costs page) to see when they run out."
        )
    if r.status == "balance_outdated":
        return (
            "More credits were applied than the balance entered had left: new credits probably "
            "arrived. Enter the balance again (Costs page) to see when they run out."
        )
    if r.status == "used_up":
        return f"Credits are used up: {after}." if with_bill else "Credits are used up."
    unknown = (
        " A credit was entered without its expiry date, so they may end sooner: enter the "
        "balance again with each credit's expiry date (Costs page)."
        if r.expiry_unknown
        else ""
    )
    if r.days_left is None or r.depletion_date is None:
        return f"{left} of credits left; none applied in the last 30 days.{unknown}"
    end = "expire" if r.expires_first else "run out"
    when = "at the latest " if r.expiry_unknown else ""
    text_ = (
        f"{left} of credits left at {money(r.burn_exact)} a day: they {end} {when}around "
        f"{r.depletion_date:%d %b %Y} (about {r.days_left} days)"
        + (f"; {after}." if with_bill else ".")
        + unknown
    )
    return f"Ending soon. {text_}" if r.status == "ending_soon" else text_
