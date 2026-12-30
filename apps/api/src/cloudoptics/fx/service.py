"""Exchange-rate lookup, staff rate entry and FX decomposition (PRD FR-FX-01..05, -07).

Rates are local currency units per 1 USD. Lookup rules:

- A manual rate always wins (FR-FX-02). The rate for the charge date is used; when that
  date has none, the latest earlier manual rate is carried forward for at most five days
  and flagged estimated (FR-FX-04).
- The reference feed is used only for a currency that has never had a manual rate, and is
  always flagged estimated.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.audit import log as audit
from cloudoptics.audit.log import Actor
from cloudoptics.platform.ids import uuid7

Basis = Literal["official", "market"]
Source = Literal["manual", "feed"]
MAX_CARRY_FORWARD = timedelta(days=5)
WARN_CHANGE = 0.05
SECOND_ADMIN_CHANGE = 0.10
#: Who the rate history says entered a manual rate. It names no staff member to anyone; the
#: platform audit log (``fx_rate.set``) keeps who did, for staff.
STAFF_ENTRANT = "Cloudoptics staff"


@dataclass(frozen=True)
class Quote:
    currency: str
    rate: float
    rate_date: date
    basis: Basis
    source: Source
    estimated: bool


@dataclass(frozen=True)
class LargeRateChangeError(Exception):
    """The new rate moves more than 5% from the previous rate or the feed (FR-FX-07)."""

    compared_with: Literal["previous", "feed"]
    reference: float
    change: float

    def __str__(self) -> str:
        return (
            f"The new rate differs from the {self.compared_with} rate ({self.reference:g}) by "
            f"{self.change:+.1%}. Check it and resend with confirm set to true."
        )


@dataclass(frozen=True)
class FxDecomposition:
    """Month-over-month local change = usage effect + FX effect (FR-FX-05)."""

    usage_effect: float
    fx_effect: float
    total: float


def decompose(
    prev_usd: float | Decimal, prev_rate: float | Decimal, cur_usd: float | Decimal,
    cur_rate: float | Decimal,
) -> FxDecomposition:  # fmt: skip
    """Usage and exchange-rate effects, in Decimal, each rounded once, half to even."""
    p_usd, p_rate = Decimal(str(prev_usd)), Decimal(str(prev_rate))
    c_usd, c_rate = Decimal(str(cur_usd)), Decimal(str(cur_rate))
    usage = (c_usd - p_usd) * p_rate
    fx = c_usd * (c_rate - p_rate)
    return FxDecomposition(*(float(_cents(v)) for v in (usage, fx, usage + fx)))


def _cents(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)


@dataclass(frozen=True)
class Conversion:
    """USD amounts converted day by day; ``rate`` is the resulting average (local per USD)."""

    local: float
    rate: float


async def convert_days(
    session: AsyncSession, currency: str, by_day: dict[date, float]
) -> Conversion | None:
    """Convert each day's USD at that day's rate (FR-FX-01); ``None`` when a day with spend
    has no usable rate, or there is no spend."""
    usd = sum((Decimal(str(v)) for v in by_day.values()), Decimal(0))
    local = Decimal(0)
    for day, amount in by_day.items():
        q = await quote(session, currency, day)
        if q is None:
            if abs(amount) >= 0.005:
                return None
            continue
        local += Decimal(str(amount)) * Decimal(str(q.rate))
    if abs(usd) < Decimal("0.005"):
        return None  # nothing to convert, and no average rate to state
    rate = (local / usd).quantize(Decimal("0.0001"), rounding=ROUND_HALF_EVEN)
    return Conversion(float(_cents(local)), float(rate))


_LATEST = (
    "SELECT rate, rate_date, basis, source FROM fx_rate WHERE currency = :ccy "
    "AND source = :source AND (CAST(:basis AS text) IS NULL OR basis = :basis) "
    "AND rate_date <= :day "
    # id last, as the book (fx.book): two rows entered in one transaction share created_at.
    "ORDER BY rate_date DESC, created_at DESC, id DESC LIMIT 1"
)


async def _latest(
    session: AsyncSession, currency: str, day: date, source: Source, basis: Basis | None
) -> Any:
    return (
        await session.execute(
            text(_LATEST), {"ccy": currency, "source": source, "basis": basis, "day": day}
        )
    ).one_or_none()


async def manual_in_force(session: AsyncSession, currency: str, day: date, basis: Basis) -> Any:
    """The manual rate in force on ``day`` for ``currency`` and ``basis``, by the lookup's own
    rule (``quote``): the newest effective date on or before ``day``, then the newest entry. A
    rate dated after ``day`` is not in force yet. Its ``rate``, ``rate_date`` and ``basis``, or
    None. No carry-forward limit: the caller judges the age (``fx.stale``)."""
    return await _latest(session, currency, day, "manual", basis)


def _quote(currency: str, row: Any, day: date, *, estimated: bool) -> Quote | None:
    if row is None or day - row.rate_date > MAX_CARRY_FORWARD:
        return None
    return Quote(
        currency=currency,
        rate=float(row.rate),
        rate_date=row.rate_date,
        basis=row.basis,
        source=row.source,
        estimated=estimated or row.rate_date != day,
    )


async def quote(
    session: AsyncSession, currency: str, day: date, basis: Basis = "official"
) -> Quote | None:
    """The rate to convert USD on ``day`` (or ``None`` when no usable rate exists)."""
    if currency == "USD":
        return Quote("USD", 1.0, day, basis, "manual", estimated=False)
    manual = await _latest(session, currency, day, "manual", basis)
    if manual is not None:
        return _quote(currency, manual, day, estimated=False)
    ever_manual = (
        await session.execute(
            text("SELECT EXISTS (SELECT 1 FROM fx_rate WHERE currency = :c AND source = 'manual')"),
            {"c": currency},
        )
    ).scalar_one()
    if ever_manual:
        return None
    feed = await _latest(session, currency, day, "feed", None)
    return _quote(currency, feed, day, estimated=True)


async def history(session: AsyncSession, currency: str, start: date, end: date) -> list[Any]:
    """Every rate for ``currency`` from ``start`` to ``end``. A manual rate's entrant is
    ``STAFF_ENTRANT``, never the staff member: ``app_user`` is not read (0089)."""
    return list(
        await session.execute(
            text(
                "SELECT currency, rate_date, basis, rate, source, source_note, reason, "
                "CASE WHEN source = 'manual' THEN CAST(:staff AS text) END AS entered_by, "
                "created_at FROM fx_rate WHERE currency = :c "
                "AND rate_date BETWEEN :start AND :end ORDER BY rate_date, created_at"
            ),
            {"c": currency, "start": start, "end": end, "staff": STAFF_ENTRANT},
        )
    )


def _change(new: float, old: float) -> float:
    return new / old - 1


async def set_rate(
    session: AsyncSession,
    *,
    actor: Actor,
    currency: str,
    rate: Decimal,
    rate_date: date,
    basis: Basis,
    source_note: str | None,
    reason: str | None,
    confirm: bool,
) -> Quote:
    """Record a manual rate. Raises ``LargeRateChangeError`` for a move over 5% unless confirmed.

    Changes over 10% are recorded with ``second_approval_required`` in the audit log; the
    two-person approval flow itself arrives with the admin console (WBS ADM-10).
    """
    previous = await _latest(session, currency, rate_date, "manual", basis)
    feed = await _latest(session, currency, rate_date, "feed", None)
    change = 0.0
    for kind, row in (("previous", previous), ("feed", feed)):
        if row is None:
            continue
        delta = _change(float(rate), float(row.rate))
        if abs(delta) > abs(change):
            change = delta
        if abs(delta) > WARN_CHANGE and not confirm:
            raise LargeRateChangeError(kind, float(row.rate), delta)  # type: ignore[arg-type]

    await session.execute(
        text(
            "INSERT INTO fx_rate (id, currency, rate_date, basis, rate, source, source_note, "
            "reason, entered_by) VALUES (:id, :c, :d, :basis, :rate, 'manual', :note, "
            ":reason, :by)"
        ),
        {
            "id": uuid7(),
            "c": currency,
            "d": rate_date,
            "basis": basis,
            "rate": rate,
            "note": source_note,
            "reason": reason,
            "by": actor.id,
        },
    )
    await audit.record(
        session,
        tenant_id=None,
        actor=actor,
        action="fx_rate.set",
        target_type="fx_rate",
        target_id=f"{currency}:{basis}:{rate_date.isoformat()}",
        before={"rate": str(previous.rate), "rate_date": previous.rate_date} if previous else None,
        after={
            "rate": str(rate),
            "rate_date": rate_date,
            "source_note": source_note,
            "reason": reason,
            "change": round(change, 4),
            "second_approval_required": abs(change) > SECOND_ADMIN_CHANGE,
        },
    )
    return Quote(currency, float(rate), rate_date, basis, "manual", estimated=False)


async def store_feed(session: AsyncSession, rates: dict[str, float], day: date, note: str) -> int:
    """Append one day's reference rates (idempotent per currency and day)."""
    stored = set(
        (
            await session.execute(
                text("SELECT currency FROM fx_rate WHERE rate_date = :d AND source = 'feed'"),
                {"d": day},
            )
        ).scalars()
    )
    rows = [
        {"id": uuid7(), "c": ccy, "d": day, "rate": rate, "note": note}
        for ccy, rate in sorted(rates.items())
        if rate > 0 and ccy not in stored
    ]
    if rows:
        await session.execute(
            text(
                "INSERT INTO fx_rate (id, currency, rate_date, basis, rate, source, source_note) "
                "VALUES (:id, :c, :d, 'market', :rate, 'feed', :note)"
            ),
            rows,
        )
    return len(rows)
