"""Typed domain error hierarchy (arch_summary.md §8, §13.1, §16.2)."""

from __future__ import annotations

from collections.abc import Mapping


class SwarmDomainError(Exception):
    """Base error for all domain and command-bus contract violations."""


class EnvelopeValidationError(SwarmDomainError):
    """Raised when a raw command envelope fails structural or schema validation."""

    def __init__(self, message: str, *, details: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.details = details


class UnknownPrimitiveError(EnvelopeValidationError):
    """Raised when an envelope references a primitive not in the registry."""

    def __init__(self, primitive: str) -> None:
        super().__init__(f"Unknown primitive: '{primitive}'", details=(primitive,))
        self.primitive = primitive


class InvalidParamsError(EnvelopeValidationError):
    """Raised when envelope params violate the registered primitive schema."""

    def __init__(self, primitive: str, details: tuple[str, ...]) -> None:
        joined = "; ".join(details)
        super().__init__(f"Invalid params for '{primitive}': {joined}", details=details)
        self.primitive = primitive


class StaleRevisionError(SwarmDomainError):
    """Raised when expected_revision does not match the current run revision."""

    def __init__(self, expected: Mapping[str, int], actual: Mapping[str, int]) -> None:
        super().__init__(f"Stale revision: expected {dict(expected)}, actual {dict(actual)}")
        self.expected = dict(expected)
        self.actual = dict(actual)


class AuthorizationError(SwarmDomainError):
    """Raised when an actor is not permitted to invoke a primitive."""

    def __init__(self, message: str, *, code: str = "unauthorized") -> None:
        super().__init__(message)
        self.code = code


class InternalPrincipalRequiredError(AuthorizationError):
    """Raised when a non-service actor attempts to invoke an internal primitive."""

    def __init__(self, primitive: str, actor_kind: str) -> None:
        super().__init__(
            f"Primitive '{primitive}' requires a service principal, got '{actor_kind}'",
            code="internal_principal_required",
        )
        self.primitive = primitive
        self.actor_kind = actor_kind


class BusOnlyMutationError(SwarmDomainError):
    """Raised when code attempts to mutate kernel state or append events outside the command bus."""


class EventSchemaCompatibilityError(SwarmDomainError):
    """Raised when an incompatible event schema change lacks a version bump."""

    def __init__(self, violations: tuple[str, ...]) -> None:
        super().__init__("Incompatible event schema change: " + "; ".join(violations))
        self.violations = violations


__all__ = [
    "AuthorizationError",
    "BusOnlyMutationError",
    "EnvelopeValidationError",
    "EventSchemaCompatibilityError",
    "InternalPrincipalRequiredError",
    "InvalidParamsError",
    "StaleRevisionError",
    "SwarmDomainError",
    "UnknownPrimitiveError",
]
