"""Exact money handling: prices are stored as integer cents, never floats."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation


def to_cents(value: str | int | Decimal) -> int:
    """Convert a price such as "38.00", "38", 38 or Decimal("38.5") to cents.

    Floats are refused on purpose: by the time a price is a float it may
    already be inexact (19.99 is stored as 19.989999...).
    """
    if isinstance(value, bool) or isinstance(value, float):
        raise TypeError(f"price must be str, int or Decimal, not {type(value).__name__}")
    try:
        amount = Decimal(str(value).strip())
    except InvalidOperation as exc:
        raise ValueError(f"invalid price: {value!r}") from exc
    if not amount.is_finite() or amount < 0:
        raise ValueError(f"invalid price: {value!r}")
    cents = amount * 100
    if cents != cents.to_integral_value():
        raise ValueError(f"price has more than 2 decimal places: {value!r}")
    return int(cents)
