"""Fees match Moomoo Canada's schedule, and a BUY's fees fit in its cash."""

from decimal import Decimal

import pytest

import fees
from fees import Schedule, order_fee, shares_within

# Read off Moomoo Canada's own fee calculator on 2026-12-01
# (https://www.moomoo.com/ca/pricing/us-stock):
# price, shares -> commission, platform fee, SEC fee.
# The calculator always shows the SEC fee; only a sell pays it.
_CALCULATOR = [
    (50.0, 100, 0.99, 1.00, 0.10),  # both minimums
    (128.28, 100, 0.99, 1.00, 0.26),
    (200.0, 3, 0.99, 1.00, 0.01),  # the SEC fee's minimum
    (1.0, 1, 0.99, 1.00, 0.01),
    (10.0, 201, 0.99, 1.00, 0.04),  # platform 1.005 rounds down to 1.00
    (10.0, 203, 0.99, 1.02, 0.04),  # platform 1.015 rounds up to 1.02
    (10.0, 205, 1.00, 1.02, 0.04),  # platform 1.025 rounds down to 1.02
    (37.77, 333, 1.63, 1.66, 0.26),  # platform 1.665 rounds down to 1.66
    (7.31, 777, 3.81, 3.88, 0.12),  # platform 3.885 rounds down to 3.88
    (50.0, 1000, 4.90, 5.00, 1.03),
    (10.0, 1001, 4.90, 5.00, 0.21),  # platform 5.005 rounds down to 5.00
    (2.0, 5000, 24.50, 25.00, 0.21),
    (123.45, 2500, 12.25, 12.50, 6.36),
]


@pytest.mark.parametrize("price, qty, commission, platform, sec", _CALCULATOR)
def test_a_buy_pays_the_commission_and_the_platform_fee(
    price, qty, commission, platform, sec
):
    assert order_fee("BUY", qty, price) == pytest.approx(commission + platform)


@pytest.mark.parametrize("price, qty, commission, platform, sec", _CALCULATOR)
def test_a_sell_also_pays_the_sec_fee(price, qty, commission, platform, sec):
    assert order_fee("SELL", qty, price) == pytest.approx(commission + platform + sec)


def test_fractional_fills_are_charged_on_what_filled():
    assert order_fee("SELL", 12.0, 110.0) == pytest.approx(2.02)  # 1.99 + 0.03


def test_nothing_filled_pays_nothing():
    assert order_fee("BUY", 0, 100.0) == 0.0
    assert order_fee("SELL", 0.0, 100.0) == 0.0


def test_the_rates_can_be_set_from_the_environment(monkeypatch):
    monkeypatch.setenv("PAPER_COMMISSION_PER_SHARE", "0.01")
    monkeypatch.setenv("PAPER_COMMISSION_MIN", "2")
    monkeypatch.setenv("PAPER_PLATFORM_FEE_PER_SHARE", "0")
    monkeypatch.setenv("PAPER_PLATFORM_FEE_MIN", "0")
    monkeypatch.setenv("PAPER_SEC_FEE_RATE", "0")
    monkeypatch.setenv("PAPER_SEC_FEE_MIN", "0")
    schedule = Schedule.from_env()

    assert schedule.commission_per_share == Decimal("0.01")
    assert order_fee("BUY", 100, 50.0, schedule) == 2.0  # the minimum
    assert order_fee("SELL", 1000, 50.0, schedule) == 10.0


def test_the_defaults_are_the_schedule(monkeypatch):
    for name in (
        "PAPER_COMMISSION_PER_SHARE",
        "PAPER_COMMISSION_MIN",
        "PAPER_PLATFORM_FEE_PER_SHARE",
        "PAPER_PLATFORM_FEE_MIN",
        "PAPER_SEC_FEE_RATE",
        "PAPER_SEC_FEE_MIN",
    ):
        monkeypatch.delenv(name, raising=False)
    assert Schedule.from_env() == fees.SCHEDULE


# ── Sizing a BUY ──────────────────────────────────────────────────────────────


def test_a_buy_leaves_room_for_its_fees():
    # 100 shares at 10 is exactly 1000, but its 1.99 in fees would overdraw.
    assert shares_within(1000.0, 10.0) == 99


def test_a_small_budget_buys_what_the_minimums_allow():
    assert shares_within(11.99, 10.0) == 1  # 10 + 1.99
    assert shares_within(11.98, 10.0) == 0


def test_no_cash_or_no_price_buys_nothing():
    assert shares_within(0.0, 10.0) == 0
    assert shares_within(-5.0, 10.0) == 0
    assert shares_within(1000.0, 0.0) == 0


@pytest.mark.parametrize("budget", [12.0, 999.0, 2475.0, 48_210.55, 1_000_000.0])
@pytest.mark.parametrize("price", [1.0, 2.0, 7.31, 37.77, 125.0, 812.4])
def test_a_buy_is_the_most_shares_whose_cost_and_fees_fit(budget, price):
    qty = shares_within(budget, price)

    def cost(q):
        return q * price + order_fee("BUY", q, price)

    if qty:
        assert cost(qty) <= budget
    assert cost(qty + 1) > budget
