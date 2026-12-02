"""What Moomoo Canada charges on a US stock or ETF order (#106).

The schedule (https://www.moomoo.com/ca/support/topic10_122), for stocks
priced at US$1 or more:

- Commission: US$0.0049 a share, at least US$0.99 an order.
- Platform fee: US$0.005 a share, at least US$1.00 an order.
- SEC fee, on sells only: 0.0000206 of the sale amount, at least US$0.01.

Each part is rounded to the cent on its own, half to even, which is what
Moomoo's fee calculator does (https://www.moomoo.com/ca/pricing/us-stock):
1.015 becomes 1.02 but 1.005 becomes 1.00. A day order filled in several
parts is charged once. Stocks under US$1 have lower rates, which are not
modelled.

Every rate can be overridden from the environment, since the schedule can
change; the defaults are the schedule as of 2026-12-01.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal

_CENT = Decimal("0.01")


@dataclass(frozen=True)
class Schedule:
    """Per-share rates and per-order minimums, in US dollars."""

    commission_per_share: Decimal
    commission_min: Decimal
    platform_per_share: Decimal
    platform_min: Decimal
    sec_rate: Decimal  # of the sale amount
    sec_min: Decimal

    @classmethod
    def from_env(cls) -> Schedule:
        """Moomoo Canada's schedule, with any rate set in the environment."""

        def rate(name: str, default: str) -> Decimal:
            return Decimal(os.getenv(name, default))

        return cls(
            commission_per_share=rate("PAPER_COMMISSION_PER_SHARE", "0.0049"),
            commission_min=rate("PAPER_COMMISSION_MIN", "0.99"),
            platform_per_share=rate("PAPER_PLATFORM_FEE_PER_SHARE", "0.005"),
            platform_min=rate("PAPER_PLATFORM_FEE_MIN", "1.00"),
            sec_rate=rate("PAPER_SEC_FEE_RATE", "0.0000206"),
            sec_min=rate("PAPER_SEC_FEE_MIN", "0.01"),
        )


# Read once at import: every cron run is a fresh process.
SCHEDULE = Schedule.from_env()


def _part(amount: Decimal, minimum: Decimal) -> Decimal:
    """One part of the fee: rounded to the cent, half to even, then the minimum."""
    return max(amount.quantize(_CENT, rounding=ROUND_HALF_EVEN), minimum)


def order_fee(
    side: str, qty: float, price: float, schedule: Schedule | None = None
) -> float:
    """The whole fee on one order of `qty` shares filled at `price`."""
    if not qty:
        return 0.0
    s = schedule or SCHEDULE
    shares = Decimal(str(qty))
    fee = _part(shares * s.commission_per_share, s.commission_min)
    fee += _part(shares * s.platform_per_share, s.platform_min)
    if side == "SELL":
        fee += _part(shares * Decimal(str(price)) * s.sec_rate, s.sec_min)
    return float(fee)


def shares_within(budget: float, price: float, schedule: Schedule | None = None) -> int:
    """The most whole shares a BUY at `price` can take, fees included, in `budget`."""
    if budget <= 0 or price <= 0:
        return 0

    def fits(qty: int) -> bool:
        return qty * price + order_fee("BUY", qty, price, schedule) <= budget

    # The cost only grows with the shares, so a binary search finds the most.
    lo, hi = 0, math.floor(budget / price)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if fits(mid):
            lo = mid
        else:
            hi = mid - 1
    return lo
