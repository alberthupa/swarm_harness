"""Acyclic discounts module depending only on models and pricing."""

from pkg.models import DEFAULT_DISCOUNT_PCT, LineItem
from pkg.pricing import line_total


def apply_discount(item: LineItem, pct: float) -> float:
    return line_total(item, discount_pct=pct)


__all__ = ["DEFAULT_DISCOUNT_PCT", "apply_discount"]
