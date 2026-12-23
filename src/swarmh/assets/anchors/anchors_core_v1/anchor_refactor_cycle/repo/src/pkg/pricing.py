"""Pricing calculations (circularly imports models and discounts!)."""

from pkg.discounts import DEFAULT_DISCOUNT_PCT
from pkg.models import LineItem

DEFAULT_TAX_RATE = 0.10


def line_total(item: LineItem, discount_pct: float = DEFAULT_DISCOUNT_PCT) -> float:
    gross = item.unit_price * item.qty
    net = gross * (1.0 - discount_pct)
    return round(net * (1.0 + item.tax_rate), 2)
