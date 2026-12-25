"""Money as its reader sees it: converted and rounded once, here (PRD v2 CUR AC4, AC5, AC7).

Every surface that shows a converted amount (the web, the PDF, the CSV and the emails) gets
it from this module, so a figure reads the same everywhere:

- Amounts stay ``Decimal`` and unrounded until shown. A USD amount that arrives as a float is
  read through ``str()`` (its shortest round-trip form, the same digits JavaScript's
  ``String(number)`` gives), never through the binary value.
- A converted amount is ``usd * rate`` of its day (past costs), or of today (forecasts,
  budgets, monthly savings: AC7). A sum over days converts each day at its own rate, adds the
  results, and rounds the total once.
- Rounding is half to even (``ROUND_HALF_EVEN``), to the currency's ISO 4217 minor unit.
- A day with spend and no rate leaves the amount in USD and says so (``no_rate``): never zero,
  never USD passed off as the other currency (fail closed).

The web gets the result as a decimal string and only lays it out (``apps/web/src/lib/money.ts``).
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Literal

from cloudoptics.fx import book
from cloudoptics.platform.api import ApiModel

ViewBasis = book.ViewBasis

#: ISO 4217 minor units that are not 2 (SIX, ISO 4217 list one, read 24 Dec 2026).
_MINOR_DIGITS: dict[str, int] = {
    **dict.fromkeys(
        (
            "BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "PYG", "RWF", "UGX",
            "UYI", "VND", "VUV", "XAF", "XOF", "XPF",
        ),
        0,
    ),
    **dict.fromkeys(("BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"), 3),
    "CLF": 4,
    "UYW": 4,
}  # fmt: skip
#: The largest USD amount accepted for showing (above any real cloud bill).
MAX_USD = Decimal("1e15")


def minor_digits(currency: str) -> int:
    return _MINOR_DIGITS.get(currency, 2)


def round_money(amount: Decimal, currency: str) -> Decimal:
    """Round once, half to even, to the currency's minor unit."""
    return amount.quantize(Decimal(1).scaleb(-minor_digits(currency)), rounding=ROUND_HALF_EVEN)


def as_decimal(value: Decimal | float | int | str) -> Decimal:
    """An amount as a Decimal: a float through its shortest decimal form, never its binary."""
    return value if isinstance(value, Decimal) else Decimal(str(value))


def decimal_text(value: Decimal) -> str:
    """A Decimal as plain digits ("-50.00", never "-5E+1")."""
    return format(abs(value) if value == 0 else value, "f")


def rate_figure(rate: Decimal | float | str) -> str:
    """A rate in words, as the web's ``formatRate`` lays it out: rounded once, half to even, to
    the 6 places a rate is kept to (``book.rate_text``), grouped, with 2 to 6 places ("1,600.00",
    "0.791234"; review round 3). Never cut to 2 places: GBP 0.791234 is not 0.79."""
    text = f"{book.rate_text(as_decimal(rate)):,f}"
    whole, _, places = text.partition(".")
    return f"{whole}.{places.rstrip('0').ljust(2, '0')}"


Kind = Literal["usd", "latest", "day", "days"]


@dataclass(frozen=True)
class Shown:
    """One amount as shown. ``amount`` is rounded to ``currency``'s minor unit.

    ``currency`` is the reader's, or USD when the reader's currency has no rate (``no_rate``;
    ``wanted`` is then the currency they read in). ``rate`` is local per 1 USD (six places):
    the day's for one amount; for a sum over days (``kind`` days) the rate of those days when
    they all had the same one, else None; None for USD. ``rate_date`` is the rate's own date,
    or the last day of a sum.
    """

    amount: Decimal
    currency: str
    wanted: str
    kind: Kind
    estimated: bool = False
    rate: Decimal | None = None
    rate_date: date | None = None
    basis: ViewBasis | None = None
    no_rate: bool = False

    @property
    def amount_text(self) -> str:
        return decimal_text(self.amount)

    @property
    def rate_text(self) -> str | None:
        return None if self.rate is None else decimal_text(book.rate_text(self.rate))

    def words(self, *, signed: bool = True) -> str:
        """ "NGN 15,380.12", "≈NGN 15,380.12" (estimated rate) or "USD 10.25 (no NGN rate)",
        for emails and notes. ``signed=False`` drops the minus sign (a fall)."""
        amount = self.amount if signed and self.amount != 0 else abs(self.amount)
        digits = minor_digits(self.currency)
        figure = f"{self.currency} {amount:,.{digits}f}"
        if self.no_rate:
            return f"{figure} (no {self.wanted} rate)"
        return f"≈{figure}" if self.estimated else figure


def usd_price(value: Decimal | float | int | str, places: int = 3) -> str:
    """A USD price as AWS sets it ("USD 0.042"), rounded once, half to even, to ``places``."""
    exact = as_decimal(value).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)
    return f"USD {exact:,.{places}f}"


def usd(value: Decimal | float | int | str) -> Shown:
    """A USD amount as billed, rounded once (no conversion)."""
    return Shown(round_money(as_decimal(value), "USD"), "USD", "USD", "usd")


class Shower:
    """Shows USD amounts in ``currency`` with the rates of ``rates`` (``fx.book.RateBook``)."""

    def __init__(self, currency: str, rates: book.RateBook | None) -> None:
        self.currency = currency
        self.rates = rates
        #: The newest rate date any amount shown so far used (an email's footer states it).
        self.newest: date | None = None

    def _used(self, day: date | None) -> None:
        if day is not None and (self.newest is None or day > self.newest):
            self.newest = day

    @property
    def converted(self) -> bool:
        return self.currency != "USD"

    def _missing(self, value: Decimal, kind: Kind) -> Shown:
        return Shown(round_money(value, "USD"), "USD", self.currency, kind, no_rate=True)

    def at(self, value: Decimal | float | int | str, quote: book.ViewQuote | None) -> Shown:
        """One amount at ``quote`` (None: no rate)."""
        amount = as_decimal(value)
        if not self.converted:
            return Shown(round_money(amount, "USD"), "USD", "USD", "latest")
        if quote is None:
            return self._missing(amount, "latest")
        self._used(quote.rate_date)
        return Shown(
            round_money(amount * quote.rate, self.currency),
            self.currency,
            self.currency,
            "latest",
            quote.estimated,
            quote.rate,
            quote.rate_date,
            quote.basis,
        )

    def latest(self, value: Decimal | float | int | str) -> Shown:
        """At today's rate: forecasts, budgets and monthly savings (AC7)."""
        return self.at(value, None if self.rates is None else self.rates.latest)

    def moved(self, value: Decimal | float | int | str, percent: int) -> Shown:
        """At today's rate moved by ``percent`` (a forecast's currency scenario, US-3.2)."""
        quote = None if self.rates is None else self.rates.latest
        if quote is not None:
            factor = 1 + Decimal(percent) / 100
            quote = dataclasses.replace(quote, rate=book.rate_text(quote.rate * factor))
        return self.at(value, quote)

    def on(self, value: Decimal | float | int | str, day: date) -> Shown:
        """A past cost at the rate of its day (AC7)."""
        shown = self.at(value, None if self.rates is None else self.rates.on(day))
        return Shown(
            shown.amount,
            shown.currency,
            shown.wanted,
            "day",
            shown.estimated,
            shown.rate,
            shown.rate_date,
            shown.basis,
            shown.no_rate,
        )

    def days(
        self,
        by_day: Mapping[date, Decimal | float | int | str],
        minus: Mapping[date, Decimal | float | int | str] | None = None,
    ) -> Shown:
        """A sum over days: each day's USD at that day's rate, added, then rounded once. A
        day with spend (half a cent or more) and no rate leaves the sum in USD. ``minus``: a
        change, this sum less another, each day at its own rate, rounded once at the end."""
        values = {d: as_decimal(v) for d, v in by_day.items()}
        for d, v in (minus or {}).items():
            values[d] = values.get(d, Decimal(0)) - as_decimal(v)
        total = sum(values.values(), Decimal(0))
        if not self.converted:
            return Shown(round_money(total, "USD"), "USD", "USD", "days")
        local = Decimal(0)
        estimated = False
        bases: set[ViewBasis] = set()
        rates: set[Decimal] = set()
        last: date | None = None
        for day in sorted(values):
            value = values[day]
            quote = None if self.rates is None else self.rates.on(day)
            if quote is None:
                if abs(value) >= book.NOTHING:
                    return self._missing(total, "days")
                continue
            if value == 0:
                continue
            local += value * quote.rate
            self._used(quote.rate_date)
            estimated = estimated or quote.estimated
            bases.add(quote.basis)
            rates.add(quote.rate)
            last = day
        # One rate for every day: that rate. Several: none here (the tooltip states the
        # period's average from the rate view); a ratio of a sum with credits can lie far
        # outside the days' rates.
        rate = next(iter(rates)) if len(rates) == 1 else None
        return Shown(
            round_money(local, self.currency),
            self.currency,
            self.currency,
            "days",
            estimated,
            rate,
            last,
            next(iter(bases)) if len(bases) == 1 else None,
        )


USD_SHOWER = Shower("USD", None)


class ShownMoney(ApiModel):
    """An amount as its reader sees it (``fx.shown``): ``amount`` is a decimal string rounded
    once, half to even, to ``currency``'s minor unit; ``rate`` (local per 1 USD, six places)
    is a string too. The web lays these out and never converts or rounds them."""

    amount: str
    currency: str
    kind: Kind
    estimated: bool
    rate: str | None
    rate_date: date | None
    basis: ViewBasis | None
    no_rate: bool

    def words(self, wanted: str | None = None) -> str:
        """The same words as ``Shown.words`` ("≈NGN 15,380.12", "USD 2.68 (no NGN rate)")."""
        return self.shown(wanted).words()

    def shown(self, wanted: str | None = None) -> Shown:
        return Shown(
            Decimal(self.amount),
            self.currency,
            wanted or self.currency,
            self.kind,
            self.estimated,
            None if self.rate is None else Decimal(self.rate),
            self.rate_date,
            self.basis,
            self.no_rate,
        )

    @classmethod
    def of(cls, shown: Shown) -> ShownMoney:
        return cls(
            amount=shown.amount_text,
            currency=shown.currency,
            kind=shown.kind,
            estimated=shown.estimated,
            rate=shown.rate_text,
            rate_date=shown.rate_date,
            basis=shown.basis,
            no_rate=shown.no_rate,
        )
