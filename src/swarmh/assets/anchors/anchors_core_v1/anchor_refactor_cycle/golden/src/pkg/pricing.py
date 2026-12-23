"""Acyclic pricing module depending only on pkg.models."""

from pkg.models import DEFAULT_DISCOUNT_PCT, DEFAULT_TAX_RATE, LineItem


def line_total(item: LineItem, discount_pct: float = DEFAULT_DISCOUNT_PCT) -> float:
    gross = item.unit_price * item.qty
    net = gross * (1.0 - discount_pct)
    return round(net * (1.0 + item.tax_rate), 2)


__all__ = ["DEFAULT_TAX_RATE", "line_total"]
