"""The plan catalogue (PRD v2 section 7, ADR-032 section 3): plans, features, spend bands and
flat prices from config, never from code, and money as whole minor units."""

from __future__ import annotations

import copy
import json
from decimal import Decimal
from typing import Any

import pytest

from cloudoptics.billing import catalogue
from cloudoptics.billing.catalogue import CatalogueError


def doc() -> dict[str, Any]:
    raw: dict[str, Any] = json.loads(catalogue.PLACEHOLDER_FILE.read_text("utf-8"))
    return copy.deepcopy(raw)


def parse(d: dict[str, Any]) -> catalogue.Catalogue:
    return catalogue.parse(json.dumps(d))


def test_the_shipped_catalogue_is_a_marked_placeholder_with_every_price() -> None:
    cat = catalogue.load()
    assert cat.placeholder is True
    for plan in catalogue.PAID_PLANS:
        for currency in catalogue.CURRENCIES:
            for interval in catalogue.INTERVALS:
                price = cat.price(plan, currency, interval)
                assert price is not None and not price.partner and not price.retired
                assert price.provider == catalogue.PROVIDER_FOR[currency]
                assert "PLACEHOLDER" in price.provider_ref


def test_providers_by_currency_follow_the_prd() -> None:
    assert catalogue.PROVIDER_FOR == {"NGN": "paystack", "USD": "stripe", "GBP": "stripe"}


def test_features_are_cumulative_and_follow_the_prd_table() -> None:
    f = catalogue.FEATURES
    assert f["free"] < f["starter"] < f["growth"] < f["scale"]
    assert "unlimited_cloud_accounts" not in f["free"]
    assert "unlimited_cloud_accounts" in f["starter"]
    assert {"spike_warning", "whatsapp", "jira"} <= f["growth"] - f["starter"]
    assert {"single_sign_on", "priority_support", "naira_price_lock"} == f["scale"] - f["growth"]
    assert catalogue.FREE_CLOUD_ACCOUNTS == 1


@pytest.mark.parametrize(
    ("average", "plan"),
    [
        ("0", "free"),
        ("2499.99", "free"),
        ("2500", "starter"),
        ("9999.99", "starter"),
        ("10000", "growth"),
        ("49999.99", "growth"),
        ("50000", "scale"),
        ("1000000", "scale"),
    ],
)
def test_bands_use_upper_ends_exclusive(average: str, plan: str) -> None:
    assert catalogue.load().band_for(Decimal(average)) == plan


def test_band_ceiling() -> None:
    cat = catalogue.load()
    assert cat.band_ceiling("starter") == Decimal("10000")
    assert cat.band_ceiling("scale") is None


@pytest.mark.parametrize(
    ("amount", "currency", "minor"),
    [("1.00", "USD", 100), ("0.5", "GBP", 50), ("1000.00", "NGN", 100000), ("12", "USD", 1200)],
)
def test_amounts_become_whole_minor_units(amount: str, currency: str, minor: int) -> None:
    assert catalogue.to_minor(amount, currency) == minor


@pytest.mark.parametrize(
    ("amount", "currency"),
    [
        ("1.005", "USD"),  # more digits than the minor unit: refused, never rounded
        ("0", "USD"),
        ("0.00", "NGN"),
        ("-1.00", "USD"),
        ("1e3", "USD"),
        ("1,000", "NGN"),
        (" 1.00", "USD"),
        ("NaN", "USD"),
    ],
)
def test_bad_amounts_are_refused(amount: str, currency: str) -> None:
    with pytest.raises(CatalogueError):
        catalogue.to_minor(amount, currency)


def test_amount_text_is_the_decimal_string_in_the_currencys_minor_unit() -> None:
    assert catalogue.amount_text(100000, "NGN") == "1000.00"
    assert catalogue.amount_text(5, "USD") == "0.05"


def test_partner_price_falls_back_to_the_standard_price() -> None:
    cat = catalogue.load()
    partner = cat.price("starter", "USD", "month", partner=True)
    assert partner is not None and partner.partner and partner.amount == "0.50"
    standard = cat.price("growth", "USD", "month", partner=True)
    assert standard is not None and not standard.partner


def test_by_ref_finds_the_price_by_provider() -> None:
    cat = catalogue.load()
    price = cat.price("growth", "NGN", "year")
    assert price is not None
    assert cat.by_ref("paystack", price.provider_ref) == price
    assert cat.by_ref("stripe", price.provider_ref) is None


def test_retired_prices_are_kept_for_existing_subscribers_but_never_offered() -> None:
    """A price the founder replaces stays known (a subscriber on it is still recognised, and a
    naira annual price stays fixed for its lock), but new checkouts get the current one."""
    d = doc()
    d["prices"].append(
        {
            "plan": "starter",
            "currency": "NGN",
            "interval": "year",
            "amount": "8000.00",
            "provider_ref": "PLN_PLACEHOLDER_starter_year_2026",
            "retired": True,
        }
    )
    cat = parse(d)
    old = cat.by_ref("paystack", "PLN_PLACEHOLDER_starter_year_2026")
    assert old is not None and old.retired and old.amount == "8000.00"
    offered = cat.price("starter", "NGN", "year")
    assert offered is not None and not offered.retired and offered.amount == "10000.00"


def test_a_retired_price_alone_is_not_an_offer() -> None:
    d = doc()
    for p in d["prices"]:
        if (p["plan"], p["currency"], p["interval"]) == ("scale", "GBP", "year"):
            p["retired"] = True
    assert parse(d).price("scale", "GBP", "year") is None


def _set(d: dict[str, Any], path: tuple[Any, ...], value: Any) -> dict[str, Any]:
    target = d
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return d


@pytest.mark.parametrize(
    ("path", "value", "message"),
    [
        (("placeholder",), "yes", "placeholder"),
        (("bands_usd",), {"free": "1", "starter": "2"}, "bands_usd"),
        (("bands_usd", "starter"), "1000", "rise"),
        (("bands_usd", "free"), 2500, "decimal string"),
        (("bands_usd", "free"), "0", "rise"),
        (("naira_lock_months",), 0, "naira_lock_months"),
        (("naira_lock_months",), True, "naira_lock_months"),
        (("prices",), {}, "list"),
        (("prices", 0, "plan"), "free", "plan"),
        (("prices", 0, "currency"), "EUR", "currency"),
        (("prices", 0, "interval"), "week", "interval"),
        (("prices", 0, "amount"), 1, "decimal string"),
        (("prices", 0, "amount"), "1.001", "minor unit"),
        (("prices", 0, "percent"), "5", "unknown price fields"),
        (("prices", 0, "provider_ref"), "PLN_x", "not a stripe"),
        (("prices", 0, "partner"), "no", "partner"),
        (("prices", 0, "retired"), "no", "retired"),
    ],
)
def test_bad_catalogues_are_refused(path: tuple[Any, ...], value: Any, message: str) -> None:
    with pytest.raises(CatalogueError, match=message):
        parse(_set(doc(), path, value))


def test_two_prices_for_the_same_offer_are_refused() -> None:
    d = doc()
    twin = dict(d["prices"][0], provider_ref="price_PLACEHOLDER_twin")
    d["prices"].append(twin)
    with pytest.raises(CatalogueError, match="two prices"):
        parse(d)


def test_a_reference_used_twice_is_refused() -> None:
    d = doc()
    d["prices"][1]["provider_ref"] = d["prices"][0]["provider_ref"]
    with pytest.raises(CatalogueError, match="used twice"):
        parse(d)


def test_a_partner_price_needs_a_standard_price() -> None:
    d = doc()
    d["prices"] = [p for p in d["prices"] if p.get("partner") or p["plan"] != "starter"]
    with pytest.raises(CatalogueError, match="needs a price"):
        parse(d)


@pytest.mark.parametrize("raw", ["", "[]", "{", "null"])
def test_not_an_object_is_refused(raw: str) -> None:
    with pytest.raises(CatalogueError):
        catalogue.parse(raw)


def test_money_rounds_half_to_even_once() -> None:
    assert catalogue.money(Decimal("2.345")) == Decimal("2.34")
    assert catalogue.money(Decimal("2.355")) == Decimal("2.36")
