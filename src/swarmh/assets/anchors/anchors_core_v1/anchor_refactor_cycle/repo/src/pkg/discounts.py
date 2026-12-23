"""Discount helpers (circularly imports pricing!)."""

from pkg.models import LineItem
from pkg.pricing import line_total

DEFAULT_DISCOUNT_PCT = 0.0


def apply_discount(item: LineItem, pct: float) -> float:
    return line_total(item, discount_pct=pct)
