"""O(n) hash-set log deduplicator preserving first-seen order."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TypeVar

T = TypeVar("T")


def dedup_preserve_order(items: Iterable[T]) -> list[T]:
    """Return unique items in first-seen order in O(n) time."""
    seen: set[T] = set()
    out: list[T] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out
