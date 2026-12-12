from decimal import Decimal

import pytest

from roupadetreino.money import to_cents


@pytest.mark.parametrize("value, cents", [
    ("38.00", 3800), ("38", 3800), ("38.5", 3850), (" 19.99 ", 1999),
    (38, 3800), (Decimal("0.10"), 10), ("0", 0),
])
def test_to_cents(value, cents):
    assert to_cents(value) == cents


@pytest.mark.parametrize("value", ["abc", "", "-1.00", "19.999", "NaN", "Infinity"])
def test_to_cents_rejects_invalid(value):
    with pytest.raises(ValueError):
        to_cents(value)


def test_to_cents_refuses_floats():
    with pytest.raises(TypeError):
        to_cents(19.99)
