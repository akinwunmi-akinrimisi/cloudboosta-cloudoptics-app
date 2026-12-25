"""PRD v2 CRD AC3: how long AWS credits last (``credits.runout``), without the database.

The method (docs/adr/030-credits-countdown.md):

- AWS applies the credit that expires soonest first ("How AWS applies credits", AWS Billing User
  Guide), and a credit offsets eligible charges for the whole billing cycle in which it expires
  (AWS Promotional Credit Terms §9); the billing cycle starts on the 1st of each month. So a
  credit covers charges up to the last day of its expiry month.
- The days since the entered balance are replayed in that order: what each day's bill shows as
  credits applied comes off the credit in use; a credit past its cover date loses what is left.
- From the latest day of bills the 30-day burn carries on, credit by credit in the same order.
  The run-out date is the last day the credits fully cover (a fraction of a day rounds down, so
  the date is never late).
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from cloudoptics.credits import runout
from cloudoptics.credits.runout import Credit
from cloudoptics.trends import forecast

D = Decimal
SEP20, SEP30 = date(2026, 9, 20), date(2026, 9, 30)


def every_day(first: date, last: date, amount: str) -> dict[date, Decimal]:
    return {first + timedelta(days=i): D(amount) for i in range((last - first).days + 1)}


def test_crd_ac3_one_credit_runs_out_at_the_burn() -> None:
    left = runout.left_after(
        [Credit(D(1500))], SEP20, SEP30, every_day(date(2026, 9, 21), SEP30, "15")
    )
    assert left.total == D(1350) and left.over == 0 and left.expired == 0
    r = runout.run_out(left, D(15), SEP30)
    assert (r.on, r.expires_first, r.expiring_unused) == (date(2026, 12, 29), False, 0)


def test_crd_ac3_a_fraction_of_a_day_rounds_down() -> None:
    left = runout.left_after([Credit(D(100))], SEP30, SEP30, {})
    assert runout.run_out(left, D(30), SEP30).on == date(2026, 10, 3)  # 3.33 days
    assert runout.run_out(left, D(25), SEP30).on == date(2026, 10, 4)  # exactly 4 days
    assert runout.run_out(left, D(40), SEP30).on == date(2026, 10, 2)  # 2.5 days: not 3
    assert runout.run_out(left, D(35), SEP30).on == date(2026, 10, 2)  # 2.86 days: not 3


def test_crd_ac3_a_credit_covers_its_whole_expiry_month() -> None:
    assert runout.covers_until(date(2026, 10, 1)) == date(2026, 10, 31)
    assert runout.covers_until(date(2027, 2, 14)) == date(2027, 2, 28)
    assert runout.covers_until(date(2028, 2, 14)) == date(2028, 2, 29)
    assert runout.covers_until(date(2026, 12, 31)) == date(2026, 12, 31)
    assert runout.covers_until(None) is None
    # Another cloud's credit (rules checked in 7a): the expiry date itself.
    assert runout.covers_until(date(2026, 10, 1), whole_month=False) == date(2026, 10, 1)
    left = runout.left_after(
        [Credit(D(1000), date(2026, 10, 15))], SEP30, SEP30, {}, whole_month=False
    )
    assert runout.run_out(left, D(10), SEP30).on == date(2026, 10, 15)


def test_crd_ac3_credits_that_expire_before_they_are_used_up_end_at_the_expiry() -> None:
    left = runout.left_after([Credit(D(1000), date(2026, 10, 15))], SEP30, SEP30, {})
    r = runout.run_out(left, D(10), SEP30)
    # Covered to 31 Oct (31 days at 10 = 310 used); 690 expires unused.
    assert (r.on, r.expires_first, r.expiring_unused) == (date(2026, 10, 31), True, D(690))
    # Used up first when the burn is high enough: the earlier wins.
    r = runout.run_out(left, D(50), SEP30)
    assert (r.on, r.expires_first, r.expiring_unused) == (date(2026, 10, 20), False, 0)
    # Exactly used up on the expiry day: used up, nothing lost.
    exact = runout.left_after([Credit(D(310), date(2026, 10, 15))], SEP30, SEP30, {})
    r = runout.run_out(exact, D(10), SEP30)
    assert (r.on, r.expires_first, r.expiring_unused) == (date(2026, 10, 31), False, 0)


def test_crd_ac3_several_credits_are_used_soonest_expiry_first() -> None:
    # Entered in any order: the one expiring first is used first, then the one without expiry.
    credits = [Credit(D(500)), Credit(D(100), date(2026, 10, 10))]
    assert [c.amount for c in runout.in_order(credits)] == [D(100), D(500)]
    left = runout.left_after(credits, SEP30, SEP30, {})
    r = runout.run_out(left, D(10), SEP30)
    assert (r.on, r.expires_first, r.expiring_unused) == (date(2026, 11, 29), False, 0)  # 10 + 50
    # Two expiring in the same month: the sooner date first, though both cover all October.
    same = [Credit(D(1), date(2026, 10, 20)), Credit(D(2), date(2026, 10, 5))]
    assert [c.amount for c in runout.in_order(same)] == [D(2), D(1)]


def test_crd_ac3_several_credits_when_the_first_expires_unused() -> None:
    credits = [Credit(D(200)), Credit(D(500), date(2026, 10, 5))]
    left = runout.left_after(credits, SEP30, SEP30, {})
    r = runout.run_out(left, D(10), SEP30)
    # 310 of the October credit used by 31 Oct, 190 lost; then 20 days of the other.
    assert (r.on, r.expires_first, r.expiring_unused) == (date(2026, 11, 20), False, D(190))
    # Two credits that both expire: the later one ends the run.
    both = [Credit(D(100), date(2026, 10, 5)), Credit(D(1000), date(2026, 11, 20))]
    r = runout.run_out(runout.left_after(both, SEP30, SEP30, {}), D(10), SEP30)
    assert (r.on, r.expires_first, r.expiring_unused) == (date(2026, 11, 30), True, D(490))


def test_crd_ac3_the_replay_uses_the_soonest_expiry_and_loses_what_expired() -> None:
    credits = [Credit(D(1000)), Credit(D(100), date(2026, 9, 25))]  # covers to 30 Sep
    left = runout.left_after(
        credits, SEP20, date(2026, 10, 5), every_day(date(2026, 9, 21), date(2026, 10, 5), "5")
    )
    # 50 of the September credit used to 30 Sep, the other 50 lost on 1 Oct; 25 from the rest.
    assert left.expired == D(50) and left.total == D(975) and left.over == 0
    assert left.parts == ((D(0), date(2026, 9, 30)), (D(975), None))


def test_crd_ac3_zero_burn_ends_at_the_last_expiry_or_never() -> None:
    dated = runout.left_after(
        [Credit(D(300), date(2026, 11, 3)), Credit(D(50), date(2026, 10, 3))], SEP30, SEP30, {}
    )
    for burn in (D(0), D("0.004"), D(-3)):  # none, under half a cent, or credits given back
        r = runout.run_out(dated, burn, SEP30)
        assert (r.on, r.expires_first, r.expiring_unused) == (date(2026, 11, 30), True, D(350))
    open_ended = runout.left_after(
        [Credit(D(300)), Credit(D(50), date(2026, 10, 3))], SEP30, SEP30, {}
    )
    r = runout.run_out(open_ended, D(0), SEP30)
    assert (r.on, r.expires_first, r.expiring_unused) == (None, False, D(50))


def test_crd_ac3_a_burn_that_would_last_over_ten_years_is_never() -> None:
    left = runout.left_after([Credit(D(36500))], SEP30, SEP30, {})
    assert runout.run_out(left, D(10), SEP30).on == SEP30 + timedelta(days=3650)
    assert runout.run_out(left, D("9.99"), SEP30).on is None


def test_crd_ac3_credits_already_gone() -> None:
    # Used up on 27 Sep (6 days at 15 = 90, the 7th takes the last 10), and the bills show no
    # credits after that: gone, by use, on 27 Sep.
    applied = every_day(date(2026, 9, 21), date(2026, 9, 26), "15") | {date(2026, 9, 27): D(10)}
    left = runout.left_after([Credit(D(100))], SEP20, SEP30, applied)
    assert (left.total, left.over, left.gone_on, left.gone_by_expiry) == (
        0,
        0,
        date(2026, 9, 27),
        False,
    )
    r = runout.run_out(left, D(0), SEP30)
    assert (r.on, r.expires_first) == (date(2026, 9, 27), False)
    # Expired before the latest bills: gone on the last day it covered.
    left = runout.left_after([Credit(D(100), date(2026, 8, 31))], date(2026, 8, 20), SEP30, {})
    assert (left.total, left.expired, left.gone_on, left.gone_by_expiry) == (
        0,
        D(100),
        date(2026, 8, 31),
        True,
    )
    assert runout.run_out(left, D(5), SEP30).on == date(2026, 8, 31)
    # A balance entered as zero is gone on its own date.
    left = runout.left_after([Credit(D(0))], SEP20, SEP30, {})
    assert (left.total, left.gone_on) == (0, SEP20)


def test_crd_ac3_credits_added_after_the_balance_show_as_more_applied_than_entered() -> None:
    # The bills keep showing credits after the entered 100 is spent: new credits arrived.
    left = runout.left_after(
        [Credit(D(100))], SEP20, SEP30, every_day(date(2026, 9, 21), SEP30, "20")
    )
    assert (left.total, left.over) == (0, D(100))
    assert runout.outdated(left, [Credit(D(100))])
    # A dollar over (rounding of the console's figure) is not.
    small = runout.left_after([Credit(D(100))], SEP20, SEP30, {date(2026, 9, 21): D(101)})
    assert small.over == D(1) and not runout.outdated(small, [Credit(D(100))])
    # Over 1% of a large balance is.
    big = [Credit(D(10_000))]
    assert not runout.outdated(runout.left_after(big, SEP20, SEP30, {SEP30: D(10_100)}), big)
    assert runout.outdated(runout.left_after(big, SEP20, SEP30, {SEP30: D("10100.01")}), big)


def test_crd_ac3_a_day_of_credits_given_back_returns_to_the_credit_in_use() -> None:
    # Credits applied 30, then -10 (a credit taken back, or a correction), then 30.
    applied = {date(2026, 9, 21): D(30), date(2026, 9, 22): D(-10), date(2026, 9, 23): D(30)}
    left = runout.left_after(
        [Credit(D(100), date(2026, 12, 1)), Credit(D(100))], SEP20, SEP30, applied
    )
    assert left.parts == ((D(50), date(2026, 12, 31)), (D(100), None))
    # Given back after all were used: the credits are not gone any more.
    applied = {date(2026, 9, 21): D(100), date(2026, 9, 22): D(-20)}
    left = runout.left_after([Credit(D(100))], SEP20, SEP30, applied)
    assert (left.total, left.gone_on) == (D(20), None)


def test_crd_ac3_days_left_count_from_today() -> None:
    assert runout.days_left(date(2026, 12, 29), date(2026, 12, 25)) == 4
    assert runout.days_left(date(2026, 12, 25), date(2026, 12, 25)) == 0
    assert runout.days_left(date(2026, 12, 20), date(2026, 12, 25)) == 0  # never negative
    assert runout.days_left(None, date(2026, 12, 25)) is None


def test_crd_ac3_the_first_full_month_follows_the_run_out_month() -> None:
    assert runout.first_full_month(date(2027, 3, 15), date(2027, 1, 10)) == date(2027, 4, 1)
    assert runout.first_full_month(date(2027, 3, 31), date(2027, 1, 10)) == date(2027, 4, 1)
    assert runout.first_full_month(date(2027, 3, 1), date(2027, 1, 10)) == date(2027, 4, 1)
    assert runout.first_full_month(date(2026, 12, 2), date(2026, 11, 1)) == date(2027, 1, 1)
    # Ran out before the latest bills: the month after the latest bills.
    assert runout.first_full_month(date(2027, 1, 10), date(2027, 3, 20)) == date(2027, 4, 1)


def test_crd_ac3_the_first_months_bill_keeps_its_amount_before_rounding() -> None:
    """Review 4: the first full month's bill carries its amount before rounding to the cent,
    so a conversion rounds once: USD 620.093 at NGN 1,550.25 is NGN 961,299.17, not the
    961,294.52 of the USD rounded to 620.09 first."""
    line = forecast.Fit(20.003, 0.0, 0.0, 20.003, "run_rate")
    bill = forecast.project(line, date(2026, 9, 1), date(2027, 1, 1), 0.0, 0.0, 3)
    assert bill.amount == 620.09  # the USD figure shown, to the cent
    amount, low, high = bill.exact_amounts()
    assert amount == Decimal("620.093") and low < amount < high
    assert (amount * Decimal("1550.25")).quantize(Decimal("0.01")) == Decimal("961299.17")
