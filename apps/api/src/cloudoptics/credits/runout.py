"""How long AWS credits last (PRD v2 CRD AC3): pure, exact (``Decimal``), no database.

The method (ADR-030 §3; AWS sources there, read 25 Dec 2026):

- AWS applies the credit that expires soonest first (AWS Billing User Guide, "How AWS applies
  credits"). A credit offsets eligible charges for the whole billing cycle in which it expires
  (AWS Promotional Credit Terms §9), and the billing cycle starts on the 1st of each month: a
  credit covers charges up to the last day of its expiry month (``covers_until``).
- ``left_after``: the days since the entered balance replayed in that order. Each day's credits
  applied (from the bills) come off the credit in use; a credit past its cover date loses what
  is left (``expired``). Credits given back (a negative day) return to the first credit still
  valid. Credits applied beyond every credit entered (``over``) mean the balance is out of date:
  more credits arrived since (``outdated``).
- ``run_out``: from the latest day of bills the burn carries on, credit by credit in the same
  order. The run-out date is the last day the credits fully cover: a fraction of a day rounds
  down, so the date is never late. A burn under half a cent a day uses nothing, so the credits
  end when the last one expires, or never. Over ten years away is never.
- A credit with no expiry date: every AWS credit has one, and the API requires it; only a
  balance entered before (v1) lacks it. The maths then treats it as never expiring, which gives
  the latest the credits could last: the runway says so (``expiry_unknown``), never "safe".
- ``last_cycle_end``: AWS updates "Amount remaining" at the end of each billing cycle, so a
  balance read from it is as of the last day of last month.
"""

from __future__ import annotations

import calendar
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

#: Half a cent: less is nothing (the bills' rounding).
NOTHING = Decimal("0.005")
#: More applied than the credits entered by over this, or over 1% of them, is not rounding.
OUTDATED_OVER = Decimal(1)
#: A run-out further away than this is "not at this rate".
NEVER_DAYS = 3650
ZERO = Decimal(0)


@dataclass(frozen=True)
class Credit:
    """One credit as an admin entered it from the AWS Billing console: what was left on the
    balance date, and its expiry date (None: a v1 balance entered without one)."""

    amount: Decimal
    expires_on: date | None = None


def last_cycle_end(today: date) -> date:
    """The day AWS's "Amount remaining" is as of: the end of the last billing cycle (AWS
    Billing User Guide, "View your credit balance and credit details")."""
    return today.replace(day=1) - timedelta(days=1)


def covers_until(expires_on: date | None, whole_month: bool = True) -> date | None:
    """The last day a credit expiring on ``expires_on`` offsets charges: the end of that
    month's billing cycle (AWS Promotional Credit Terms §9). ``whole_month`` False (another
    cloud's credit, whose rules 7a checks): the expiry date itself."""
    if expires_on is None or not whole_month:
        return expires_on
    last = calendar.monthrange(expires_on.year, expires_on.month)[1]
    return expires_on.replace(day=last)


def _key(c: Credit) -> tuple[bool, date]:
    return (c.expires_on is None, c.expires_on or date.max)


def in_order(credits: Sequence[Credit]) -> list[Credit]:
    """The order AWS applies credits in: soonest expiry date first, those without one last (a
    stable sort: AWS's next rules, fewest eligible services and then the oldest, are not on the
    Credits page, so equal dates keep the order entered)."""
    return sorted(credits, key=_key)


@dataclass(frozen=True)
class Left:
    """The credits after the replay, at the end of the latest day of bills."""

    #: (amount left, last day covered), in the order AWS applies them.
    parts: tuple[tuple[Decimal, date | None], ...]
    #: Lost to expiry before the latest bills.
    expired: Decimal
    #: Applied beyond every credit entered.
    over: Decimal
    #: The last day the credits covered, once all are gone (used up or expired).
    gone_on: date | None
    gone_by_expiry: bool

    @property
    def total(self) -> Decimal:
        return sum((a for a, _ in self.parts), ZERO)


def left_after(
    credits: Sequence[Credit],
    as_of: date,
    last: date,
    applied: Mapping[date, Decimal],
    whole_month: bool = True,
) -> Left:
    """Replay the credits applied on each day after ``as_of`` up to ``last``."""
    ordered = in_order(credits)
    amounts = [max(c.amount, ZERO) for c in ordered]
    until = [covers_until(c.expires_on, whole_month) for c in ordered]
    expired = over = ZERO
    gone_on: date | None = as_of if sum(amounts, ZERO) <= NOTHING else None
    by_expiry = False
    day = as_of
    while day < last:
        day += timedelta(days=1)
        valid: list[int] = []
        for i, end in enumerate(until):
            if end is None or end >= day:
                valid.append(i)
            elif amounts[i] > 0:
                expired += amounts[i]
                amounts[i] = ZERO
                if gone_on is None and sum(amounts, ZERO) <= NOTHING:
                    gone_on, by_expiry = end, True
        x = applied.get(day, ZERO)
        if x > 0:
            for i in valid:
                take = min(x, amounts[i])
                amounts[i] -= take
                x -= take
            over += x
            if gone_on is None and sum(amounts, ZERO) <= NOTHING:
                gone_on, by_expiry = day, False
        elif x < 0 and valid:
            amounts[valid[0]] -= x
            if sum(amounts, ZERO) > NOTHING:
                gone_on, by_expiry = None, False
    return Left(tuple(zip(amounts, until, strict=True)), expired, over, gone_on, by_expiry)


def outdated(left: Left, credits: Sequence[Credit]) -> bool:
    """More credits applied than were entered, by over USD 1 or 1% of them: the balance is out
    of date (credits were added since it was read, or it was entered too low)."""
    entered = sum((max(c.amount, ZERO) for c in credits), ZERO)
    return left.over > max(OUTDATED_OVER, entered / 100)


@dataclass(frozen=True)
class RunOut:
    #: The last day the credits fully cover; None: not at this rate.
    on: date | None
    #: They end because the last one used expires, not because it is used up.
    expires_first: bool
    #: What will expire unused at this burn.
    expiring_unused: Decimal


def run_out(left: Left, burn: Decimal, last: date) -> RunOut:
    """When the credits left at the end of ``last`` end, at ``burn`` a day."""
    if left.total <= NOTHING:
        return RunOut(left.gone_on, left.gone_by_expiry, ZERO)
    live = [(a, u) for a, u in left.parts if a > NOTHING]
    if burn < NOTHING:
        if any(u is None for _, u in live):
            return RunOut(None, False, sum((a for a, u in live if u is not None), ZERO))
        return RunOut(max(u for _, u in live if u is not None), True, left.total)
    t = ZERO
    unused = ZERO
    by_expiry = False
    for amount, until in live:
        need = amount / burn
        if until is not None:
            available = Decimal((until - last).days)
            if available <= t:
                unused += amount
                continue
            if t + need > available:
                unused += amount - burn * (available - t)
                t, by_expiry = available, True
                continue
        t += need
        by_expiry = False
    if t > NEVER_DAYS:
        return RunOut(None, False, unused)
    return RunOut(last + timedelta(days=int(t)), by_expiry, unused)


def days_left(on: date | None, today: date) -> int | None:
    """Whole days from ``today`` to the run-out date; 0 once it is today or past."""
    return None if on is None else max((on - today).days, 0)


def first_full_month(on: date, last: date) -> date:
    """The first calendar month with no credits at all: the one after the month they run out
    in, or after the latest bills when they ran out before those."""
    day = max(on, last)
    return (day.replace(day=1) + timedelta(days=32)).replace(day=1)
