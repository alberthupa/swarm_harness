"""Domain models (circularly imports pricing!)."""

from dataclasses import dataclass

from pkg.pricing import DEFAULT_TAX_RATE


@dataclass(frozen=True)
class LineItem:
    name: str
    unit_price: float
    qty: int = 1
    tax_rate: float = DEFAULT_TAX_RATE
