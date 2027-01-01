"""Plans, what each includes, spend bands and prices (PRD v2 section 7, ADR-032).

What a plan includes is the PRD's own table and lives here. What a plan costs and where its
spend band ends are not decided yet (founder decision D1), so they never live in code: they come
from a JSON catalogue (``CLOUDOPTICS_BILLING_CATALOGUE_JSON``, else ``prices_placeholder.json``,
whose values are marked as placeholders and which the API refuses to run on in staging or
production with billing on).

Money rules (the repo's, PRD v2 CUR): a price is a whole number of the currency's minor units
(kobo, pence, cents), read from a decimal string that may not have more digits than the
currency's ISO 4217 minor unit, so nothing is ever rounded here. The API sends decimal strings;
the web only formats them. A price is flat per plan, currency and interval: never a percentage
of spend or savings (PRD section 7).

Spend bands use the average of the last three full months of AWS spend in USD (``bands_usd``
holds each band's upper end, exclusive; Scale has none).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, get_args

from cloudoptics.fx.shown import decimal_text, minor_digits

Plan = Literal["free", "starter", "growth", "scale"]
PaidPlan = Literal["starter", "growth", "scale"]
Currency = Literal["USD", "GBP", "NGN"]
Interval = Literal["month", "year"]
ProviderName = Literal["stripe", "paystack"]

PLANS: tuple[Plan, ...] = get_args(Plan)
PAID_PLANS: tuple[PaidPlan, ...] = get_args(PaidPlan)
CURRENCIES: tuple[Currency, ...] = get_args(Currency)
INTERVALS: tuple[Interval, ...] = get_args(Interval)
RANK: dict[str, int] = {plan: rank for rank, plan in enumerate(PLANS)}

#: PRD section 7: Paystack takes naira, Stripe takes US dollars and pounds.
PROVIDER_FOR: dict[Currency, ProviderName] = {"NGN": "paystack", "USD": "stripe", "GBP": "stripe"}

Feature = Literal[
    "cost_views",
    "guardrail_check",
    "credits_countdown",
    "weekly_review",
    "email_alerts",
    "unlimited_cloud_accounts",
    "all_recommendations",
    "exchange_rate_truth",
    "slack_teams",
    "cost_map",
    "deployment_advice",
    "spike_warning",
    "whatsapp",
    "jira",
    "single_sign_on",
    "priority_support",
    "naira_price_lock",
]
_FREE = frozenset[Feature](
    {"cost_views", "guardrail_check", "credits_countdown", "weekly_review", "email_alerts"}
)
_STARTER = _FREE | frozenset[Feature](
    {
        "unlimited_cloud_accounts",
        "all_recommendations",
        "exchange_rate_truth",
        "slack_teams",
        "cost_map",
        "deployment_advice",
    }
)
_GROWTH = _STARTER | frozenset[Feature]({"spike_warning", "whatsapp", "jira"})
_SCALE = _GROWTH | frozenset[Feature]({"single_sign_on", "priority_support", "naira_price_lock"})
#: PRD section 7, row by row ("Everything in Starter plus ...", "Everything plus ...").
FEATURES: dict[Plan, frozenset[Feature]] = {
    "free": _FREE,
    "starter": _STARTER,
    "growth": _GROWTH,
    "scale": _SCALE,
}
#: PRD section 7: Free includes "One cloud account"; the paid plans have no limit.
FREE_CLOUD_ACCOUNTS = 1

_STRIPE_PRICE = re.compile(r"price_[A-Za-z0-9_]{1,200}")
PAYSTACK_PLAN = re.compile(r"PLN_[A-Za-z0-9_]{1,200}")
_REF_PATTERN: dict[ProviderName, re.Pattern[str]] = {
    "stripe": _STRIPE_PRICE,
    "paystack": PAYSTACK_PLAN,
}
PLACEHOLDER_FILE = Path(__file__).with_name("prices_placeholder.json")


class CatalogueError(ValueError):
    """The catalogue JSON is not usable (the API and worker refuse to start). Its message names
    the price's position and the field, never a value: the refusal reaches the deploy log, and
    a value in the wrong place could be a key pasted by mistake."""


def higher(a: Plan, b: Plan) -> Plan:
    return a if RANK[a] >= RANK[b] else b


def amount_text(amount_minor: int, currency: str) -> str:
    """A whole number of minor units as the decimal string the API sends ("1500.00")."""
    digits = minor_digits(currency)
    return decimal_text(Decimal(amount_minor).scaleb(-digits).quantize(Decimal(1).scaleb(-digits)))


def to_minor(amount: str, currency: str) -> int:
    """A decimal string in major units as minor units; refuses more digits than the currency's
    minor unit (nothing is rounded) and anything but a plain positive decimal."""
    if not re.fullmatch(r"\d{1,12}(\.\d{1,4})?", amount):
        raise CatalogueError("amount is not a plain decimal string")
    try:
        value = Decimal(amount)
    except InvalidOperation as exc:  # pragma: no cover - the pattern above already refuses
        raise CatalogueError("amount is not a decimal") from exc
    scaled = value.scaleb(minor_digits(currency))
    if scaled != scaled.to_integral_value():
        raise CatalogueError(f"amount has more digits than {currency}'s minor unit")
    if scaled <= 0:
        raise CatalogueError("amount must be above zero")
    return int(scaled)


@dataclass(frozen=True)
class Price:
    plan: PaidPlan
    currency: Currency
    interval: Interval
    amount_minor: int
    #: The Stripe Price ID (USD, GBP) or the Paystack plan code (NGN).
    provider_ref: str
    #: The design partners' launch price (PRD section 7: "plus a launch discount").
    partner: bool = False
    #: A replaced price: still recognised for the subscribers already on it (a naira annual
    #: price stays fixed for ``naira_lock_months``), never offered to a new checkout.
    retired: bool = False

    @property
    def provider(self) -> ProviderName:
        return PROVIDER_FOR[self.currency]

    @property
    def amount(self) -> str:
        return amount_text(self.amount_minor, self.currency)


@dataclass(frozen=True)
class Catalogue:
    placeholder: bool
    #: Each band's upper end in USD a month (exclusive), lowest first; Scale has none.
    bands: tuple[tuple[Plan, Decimal], ...]
    prices: tuple[Price, ...]
    naira_lock_months: int

    def price(
        self, plan: str, currency: str, interval: str, *, partner: bool = False
    ) -> Price | None:
        """The price to charge; a design partner gets the launch price where one is set."""
        found = None
        for p in self.prices:
            if p.retired:
                continue
            if (p.plan, p.currency, p.interval) == (plan, currency, interval):
                if p.partner == partner:
                    return p
                if not p.partner:
                    found = p
        return found

    def by_ref(self, provider: ProviderName, ref: str) -> Price | None:
        for p in self.prices:
            if p.provider == provider and p.provider_ref == ref:
                return p
        return None

    def band_for(self, average_usd: Decimal) -> Plan:
        for plan, upper in self.bands:
            if average_usd < upper:
                return plan
        return "scale"

    def band_ceiling(self, plan: Plan) -> Decimal | None:
        return dict(self.bands).get(plan)


def _field(entry: dict[str, Any], where: str, name: str, allowed: tuple[str, ...]) -> str:
    value = entry.get(name)
    if value not in allowed:
        raise CatalogueError(f"{where}.{name} must be one of {', '.join(allowed)}")
    return str(value)


def parse(raw: str) -> Catalogue:
    """Parse and check a catalogue JSON document (every rule is a refusal, never a guess)."""
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CatalogueError("the billing catalogue is not valid JSON") from exc
    if not isinstance(doc, dict):
        raise CatalogueError("the billing catalogue must be a JSON object")
    placeholder = doc.get("placeholder", False)
    if not isinstance(placeholder, bool):
        raise CatalogueError("placeholder must be true or false")
    bands_doc = doc.get("bands_usd")
    if not isinstance(bands_doc, dict) or set(bands_doc) != {"free", "starter", "growth"}:
        raise CatalogueError("bands_usd must give the upper ends of free, starter and growth")
    bands: list[tuple[Plan, Decimal]] = []
    for plan in ("free", "starter", "growth"):
        upper = bands_doc[plan]
        if not isinstance(upper, str) or not re.fullmatch(r"\d{1,12}(\.\d{1,2})?", upper):
            raise CatalogueError(f"bands_usd.{plan} must be a decimal string")
        bands.append((plan, Decimal(upper)))
    if not 0 < bands[0][1] < bands[1][1] < bands[2][1]:
        raise CatalogueError("bands_usd must rise from free to growth, above zero")
    lock = doc.get("naira_lock_months", 12)
    if not isinstance(lock, int) or isinstance(lock, bool) or not 1 <= lock <= 36:
        raise CatalogueError("naira_lock_months must be a whole number from 1 to 36")
    entries = doc.get("prices")
    if not isinstance(entries, list):
        raise CatalogueError("prices must be a list")
    prices: list[Price] = []
    keys: set[tuple[str, str, str, bool]] = set()
    refs: set[str] = set()
    for index, entry in enumerate(entries):
        where = f"prices[{index}]"
        if not isinstance(entry, dict):
            raise CatalogueError(f"{where} must be a JSON object")
        unknown = set(entry) - {
            "plan",
            "currency",
            "interval",
            "amount",
            "provider_ref",
            "partner",
            "retired",
        }
        if unknown:  # their names are not shown either: any text can be a key
            raise CatalogueError(f"{where} has unknown price fields ({len(unknown)})")
        plan = _field(entry, where, "plan", PAID_PLANS)
        currency = _field(entry, where, "currency", CURRENCIES)
        interval = _field(entry, where, "interval", INTERVALS)
        partner = entry.get("partner", False)
        if not isinstance(partner, bool):
            raise CatalogueError(f"{where}.partner must be true or false")
        retired = entry.get("retired", False)
        if not isinstance(retired, bool):
            raise CatalogueError(f"{where}.retired must be true or false")
        amount = entry.get("amount")
        if not isinstance(amount, str):
            raise CatalogueError(f"{where}.amount must be a decimal string")
        try:
            amount_minor = to_minor(amount, currency)
        except CatalogueError as exc:
            raise CatalogueError(f"{where}.{exc}") from exc
        ref = entry.get("provider_ref")
        provider = PROVIDER_FOR[currency]  # type: ignore[index]
        if not isinstance(ref, str) or not _REF_PATTERN[provider].fullmatch(ref):
            raise CatalogueError(f"{where}.provider_ref is not a {provider} reference")
        key = (plan, currency, interval, partner)
        if not retired and key in keys:  # checked values: a plan, a currency, an interval
            raise CatalogueError(f"two prices for {plan} {currency} {interval}")
        if ref in refs:
            raise CatalogueError(f"{where}.provider_ref is used twice")
        if not retired:
            keys.add(key)
        refs.add(ref)
        prices.append(
            Price(
                plan=plan,  # type: ignore[arg-type]
                currency=currency,  # type: ignore[arg-type]
                interval=interval,  # type: ignore[arg-type]
                amount_minor=amount_minor,
                provider_ref=ref,
                partner=partner,
                retired=retired,
            )
        )
    for plan, currency, interval, partner in keys:
        if partner and (plan, currency, interval, False) not in keys:
            raise CatalogueError(f"a partner price for {plan} {currency} {interval} needs a price")
    return Catalogue(
        placeholder=placeholder, bands=tuple(bands), prices=tuple(prices), naira_lock_months=lock
    )


@lru_cache(maxsize=4)
def _cached(raw: str) -> Catalogue:
    return parse(raw)


def load(raw: str = "") -> Catalogue:
    """The configured catalogue (``raw``, the setting's value) or the placeholder file."""
    return _cached(raw or PLACEHOLDER_FILE.read_text("utf-8"))


def money(amount: Decimal) -> Decimal:
    """A USD average shown to the cent, rounded once, half to even (the repo's money rule)."""
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
