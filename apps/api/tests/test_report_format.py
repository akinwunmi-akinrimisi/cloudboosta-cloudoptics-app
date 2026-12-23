"""The evidence pack's number formatters (plan Task 25; the Task 26 names, ``report/copy.py``).

Every number the wording may say is one of these strings, so the Task 26 validator compares
strings. The edge cases (#185 review fix round 1, 5): a value that rounds up to the next style
gets that style, no "-$0.00", one style across a range, tiny paybacks say "under 0.1 months",
never scientific notation, and NaN or infinity is refused, never printed."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from cloudoptics.costmap.deploy.payback import PaybackRange
from cloudoptics.costmap.deploy.types import Range
from cloudoptics.costmap.report.copy import (
    fmt_days,
    fmt_k,
    fmt_money,
    fmt_months,
    fmt_number,
    fmt_payback,
    fmt_pct,
    fmt_range,
    fmt_range_parts,
    fmt_weekend,
)


def r(p10: str, p50: str, p90: str) -> Range:
    return Range(Decimal(p10), Decimal(p50), Decimal(p90))


@pytest.mark.parametrize(
    ("usd", "want"),
    [
        ("1234.56", "$1,234.56"),
        ("1234.565", "$1,234.56"),  # half-even
        ("0", "$0.00"),
        ("12.5", "$12.50"),
        ("99.995", "$100.00"),
        ("100", "$100.00"),
        ("-40", "-$40.00"),
        ("-0.004", "$0.00"),  # never "-$0.00"
        ("1E+3", "$1,000.00"),  # never scientific notation
        ("1234567.891", "$1,234,567.89"),
    ],
)
def test_fmt_money(usd: str, want: str) -> None:
    assert fmt_money(Decimal(usd)) == want


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity", "sNaN"])
def test_formatters_refuse_nan_and_infinity(bad: str) -> None:
    with pytest.raises(ValueError, match="finite"):
        fmt_money(Decimal(bad))
    with pytest.raises(ValueError, match="finite"):
        fmt_pct(Decimal(bad))
    with pytest.raises(ValueError, match="finite"):
        fmt_months(Decimal(bad))
    with pytest.raises(ValueError, match="finite"):
        # A Range refuses NaN itself; a stand-in reaches the formatter.
        fmt_range_parts(SimpleNamespace(p10=Decimal(1), p50=Decimal(2), p90=Decimal(bad)))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="finite"):
        fmt_number(float("nan"))
    with pytest.raises(ValueError, match="finite"):
        fmt_number(float("inf"))


@pytest.mark.parametrize(
    ("rng", "want"),
    [
        (r("40", "70", "95"), "$40 to $95 a month, likely $70"),  # the Task 26 example
        (r("1180", "1234.4", "1500"), "$1,180 to $1,500 a month, likely $1,234"),
        # One style across the range: a value under $10 puts every value in cents.
        (r("4.5", "70", "95"), "$4.50 to $95.00 a month, likely $70.00"),
        # 9.995 rounds to $10.00, so it is whole dollars like 10 (same style as the next step).
        (r("9.995", "20", "30"), "$10 to $30 a month, likely $20"),
        (r("10", "20", "30"), "$10 to $30 a month, likely $20"),
        (r("99.995", "100", "120"), "$100 to $120 a month, likely $100"),
        (r("-40", "12", "80"), "-$40 to $80 a month, likely $12"),
        (r("-0.004", "5", "9"), "$0.00 to $9.00 a month, likely $5.00"),
    ],
)
def test_fmt_range(rng: Range, want: str) -> None:
    assert fmt_range(rng) == want
    lo, mid, hi = fmt_range_parts(rng)
    assert want == f"{lo} to {hi} a month, likely {mid}"  # the parts are the text's strings


@pytest.mark.parametrize(
    ("months", "want"),
    [
        (None, "doesn't pay back"),
        ("0", "under 0.1 months"),
        ("0.04", "under 0.1 months"),
        ("0.05", "under 0.1 months"),  # half-even: 0.0
        ("0.06", "0.1 months"),
        ("1", "1.0 month"),
        ("1.04", "1.0 month"),
        ("3.25", "3.2 months"),
        ("1E+2", "100.0 months"),
    ],
)
def test_fmt_months(months: str | None, want: str) -> None:
    assert fmt_months(None if months is None else Decimal(months)) == want


def test_fmt_payback() -> None:
    def p(p10: str | None, p50: str | None, p90: str | None) -> PaybackRange:
        return PaybackRange(
            *(None if x is None else Decimal(x) for x in (p10, p50, p90)), Decimal(0)
        )

    assert fmt_payback(p("1.5", "3.2", "6")) == "1.5 to 6.0 months, likely 3.2 months"
    assert fmt_payback(p("0.01", "0.5", "1")) == (
        "under 0.1 months to 1.0 month, likely 0.5 months"
    )
    assert fmt_payback(p("2", "5", None)) == "2.0 months or longer, likely 5.0 months"
    assert fmt_payback(p("2", None, None)) == "doesn't pay back"
    # #185 fix round 2 nit: a range that rounds to one value is said once.
    assert fmt_payback(p("1", "1", "1")) == "about 1.0 month"
    assert fmt_payback(p("2.96", "3", "3.04")) == "about 3.0 months"
    assert fmt_payback(p("0.01", "0.02", "0.04")) == "under 0.1 months"
    assert fmt_payback(p("0.96", "1", "1.1")) == "1.0 to 1.1 months, likely 1.0 month"


@pytest.mark.parametrize(
    ("x", "want"),
    [("0.12", "12%"), ("0.125", "12%"), ("1", "100%"), ("0", "0%"), ("-0.001", "0%")],
)
def test_fmt_pct(x: str, want: str) -> None:
    assert fmt_pct(Decimal(x)) == want


@pytest.mark.parametrize(
    ("value", "want"),
    [
        (0.0, "0"),
        (-0.0, "0"),
        (0.5123, "0.512"),
        (1234.0, "1,230"),
        (12345678.0, "12,300,000"),  # never "1.23e+07"
        (0.0000123, "0.0000123"),  # never "1.23e-05"
        (0.000000123, "0.000000123"),  # never "1.23E-7"
        (3.0, "3"),
        (2.5, "2.5"),
    ],
)
def test_fmt_number(value: float, want: str) -> None:
    assert fmt_number(value) == want


def test_fmt_days_and_k() -> None:
    assert fmt_days((5.0, 10.0, 20.0)) == "about 10 engineer-days (5 to 20), our estimate"
    assert fmt_days((0.5, 1.0, 2.0)) == "about 1 engineer-day (0.5 to 2), our estimate"
    assert fmt_k(3.2) == "3.2 times today's traffic"


@pytest.mark.parametrize(
    ("ratio", "want"),
    [
        (1.3, "30% more at weekends"),
        (0.4, "60% less at weekends"),
        (1.0, "the same at weekends"),
        (1.004, "the same at weekends"),
    ],
)
def test_fmt_weekend(ratio: float, want: str) -> None:
    assert fmt_weekend(ratio) == want
