"""Acyclic domain models leaf module."""

from dataclasses import dataclass

DEFAULT_TAX_RATE = 0.10
DEFAULT_DISCOUNT_PCT = 0.0


@dataclass(frozen=True)
class LineItem:
    name: str
    unit_price: float
    qty: int = 1
    tax_rate: float = DEFAULT_TAX_RATE
