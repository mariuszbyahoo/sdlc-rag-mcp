"""Order totals for the toy project."""

from __future__ import annotations


def order_total(prices: list[float], discount_percent: float = 0) -> float:
    """Return the sum of ``prices`` after a percentage discount."""
    if not 0 <= discount_percent <= 100:
        raise ValueError("discount_percent must be between 0 and 100")
    return round(sum(prices) * (1 - discount_percent / 100), 2)


def average_price(prices: list[float]) -> float:
    """Return the mean price. Fails on an empty order; the sample log shows this error."""
    return round(sum(prices) / len(prices), 2)
