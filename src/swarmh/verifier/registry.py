"""Check handler registry for the standalone deterministic verifier."""

from __future__ import annotations

from collections.abc import Iterable

from swarmh.verifier.checks import BUILTIN_CHECKS
from swarmh.verifier.ports import CheckHandler


class CheckRegistry:
    """Registry mapping namespaced check kind strings to pure `CheckHandler` instances."""

    def __init__(self, handlers: Iterable[CheckHandler] = ()) -> None:
        self._handlers: dict[str, CheckHandler] = {}
        for handler in handlers:
            self.register(handler)

    def register(self, handler: CheckHandler) -> None:
        kind = handler.kind.strip()
        if not kind:
            msg = "CheckHandler.kind must be a non-empty string"
            raise ValueError(msg)
        if kind in self._handlers:
            msg = f"Duplicate check handler registration for kind '{kind}'"
            raise ValueError(msg)
        self._handlers[kind] = handler

    def get(self, kind: str) -> CheckHandler | None:
        return self._handlers.get(kind)

    def has(self, kind: str) -> bool:
        return kind in self._handlers

    def kinds(self) -> tuple[str, ...]:
        return tuple(sorted(self._handlers.keys()))

    def copy(self) -> CheckRegistry:
        return CheckRegistry(self._handlers.values())


def default_registry() -> CheckRegistry:
    """Construct a fresh registry populated with all built-in pure check handlers."""
    return CheckRegistry(BUILTIN_CHECKS)


__all__ = ["CheckRegistry", "default_registry"]
