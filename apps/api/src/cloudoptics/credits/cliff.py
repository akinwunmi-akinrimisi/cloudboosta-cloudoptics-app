"""The cliff: the first full month without credits, and what to cut before it (PRD v2 CRD AC3,
AC4; ADR-030 §4, §5).

- ``month``: the first calendar month with no credits at all, the one after the month they run
  out in (``runout.first_full_month``). None when the date is not known well enough: no balance,
  one out of date, or credits without an expiry date that do not end within 90 days
  (``expiry_unknown``: they may end sooner).
- ``bill``: that month's bill with no credits applied, forecast by ``trends.forecast``'s months-
  ahead method on the spend before credits (``forecast.month_without_credits``), with its range.
- ``cuts``: from 90 days before the run-out (status ``ending_soon``), the open recommendations
  that cut the bill most, biggest monthly saving first, at most five (the Recommendations page's
  own figures; overlapping ones are grouped under one, so their savings add up). ``None``
  further out, and once the credits are gone (the cliff has passed; the Recommendations page
  lists them). REV (the weekly review) reads them from here; until it exists the weekly digest
  does.

Amounts are USD, exact; the reader's currency is applied by the route and the emails, at today's
rate (they are future amounts, CUR AC7).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.credits import runout, service
from cloudoptics.recommendations import queries as recommendations
from cloudoptics.trends import forecast

CUT_LIMIT = 5


@dataclass(frozen=True)
class Cliff:
    runway: service.Runway
    month: date | None
    bill: forecast.MonthForecast | None
    #: None: not within 90 days of the run-out, or already past it.
    cuts: list[recommendations.Saving] | None

    @property
    def cuts_total(self) -> Decimal:
        return sum((c.savings_usd_month for c in self.cuts or []), Decimal(0))

    @property
    def bill_after_cuts(self) -> Decimal | None:
        """The first full month's bill with every cut listed done, never below zero."""
        if self.bill is None or not self.cuts:
            return None
        return max(self.bill.exact_amounts()[0] - self.cuts_total, Decimal(0))


async def cliff(session: AsyncSession, today: date, r: service.Runway | None = None) -> Cliff:
    """Inside a tenant-scoped transaction."""
    r = r or await service.runway(session, today)
    month = bill = None
    known = r.status in ("ok", "ending_soon", "used_up")
    if known and r.depletion_date is not None and r.data_through is not None:
        month = runout.first_full_month(r.depletion_date, r.data_through)
        bill = await forecast.month_without_credits(session, month, r.data_through)
    cuts = None
    if r.status == "ending_soon":
        cuts = await recommendations.biggest_savings(session, CUT_LIMIT)
    return Cliff(r, month, bill, cuts)


CUT_TITLE = "Cut before the cliff"


def cut_summary(c: Cliff, money: Callable[[Decimal | float], str]) -> str | None:
    """One sentence on the cuts for an email (``None`` without cuts)."""
    if not c.cuts:
        return None
    many = f"The {len(c.cuts)} biggest savings" if len(c.cuts) > 1 else "The biggest saving"
    text_ = f"{many} we found, about {money(c.cuts_total)} a month"
    after = c.bill_after_cuts
    if after is not None:
        text_ += (
            f". Done before the credits run out, the first full month comes down to about "
            f"{money(after)}"
        )
    return f"{text_}."


def cut_items(c: Cliff, money: Callable[[Decimal | float], str]) -> list[str]:
    """One line per cut, biggest saving first."""
    return [
        f"{s.title}: {money(s.savings_usd_month)} a month, {s.risk_level} risk, effort {s.effort}"
        for s in c.cuts or []
    ]
