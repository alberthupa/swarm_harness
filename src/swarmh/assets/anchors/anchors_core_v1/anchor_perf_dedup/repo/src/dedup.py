"""O(n^2) log deduplicator baseline (to be optimized to O(n))."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TypeVar

T = TypeVar("T")


def dedup_preserve_order(items: Iterable[T]) -> list[T]:
    """Return unique items in first-seen order."""
    # BOTTLENECK: O(n^2) linear scan via `item not in seen` on a list!
    seen: list[T] = []
    for item in items:
        if item not in seen:
            seen.append(item)
    return seen
