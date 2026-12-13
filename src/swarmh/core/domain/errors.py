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


class StorageError(SwarmDomainError):
    """Base error for persistence and storage adapter contract violations."""


class SequenceConflictError(StorageError):
    """Raised when appending or committing events violates contiguous per-run sequencing."""

    def __init__(self, run_id: str, expected_seq: int, actual_seq: int) -> None:
        super().__init__(
            f"Sequence conflict for run '{run_id}': expected {expected_seq}, got {actual_seq}"
        )
        self.run_id = run_id
        self.expected_seq = expected_seq
        self.actual_seq = actual_seq


class BlobNotFoundError(StorageError):
    """Raised when a requested artifact blob does not exist."""

    def __init__(self, run_id: str, key: str) -> None:
        super().__init__(f"Blob '{key}' not found for run '{run_id}'")
        self.run_id = run_id
        self.key = key


class SessionError(SwarmDomainError):
    """Base error for SessionPort operations."""


class SessionNotFoundError(SessionError):
    """Raised when an operation references an unknown session id."""

    def __init__(self, session_id: str) -> None:
        super().__init__(f"Session '{session_id}' not found")
        self.session_id = session_id


class SessionBlockedError(SessionError):
    """Raised when sending to a blocked session without force (arch §10.6)."""

    def __init__(self, session_id: str, blocked_kind: str | None = None) -> None:
        detail = f" ({blocked_kind})" if blocked_kind else ""
        super().__init__(f"Session '{session_id}' is blocked{detail}; refusing unforced send")
        self.session_id = session_id
        self.blocked_kind = blocked_kind


class SessionNotReadyError(SessionError):
    """Raised when a turn-gated send times out waiting for the session to become idle/done."""

    def __init__(self, session_id: str, state: str) -> None:
        super().__init__(f"Session '{session_id}' is not ready for send (state={state})")
        self.session_id = session_id
        self.state = state


class SessionTransportError(SessionError):
    """Raised on wire/process transport failures talking to the session substrate."""


class HarnessDriverError(SwarmDomainError):
    """Raised when a harness driver cannot resolve launch settings or trust setup."""


class InvalidAgentTransitionError(SwarmDomainError):
    """Raised when an agent lifecycle state transition violates the state machine (arch §10.1)."""

    def __init__(self, agent_id: str, current_state: str, target_state: str) -> None:
        super().__init__(
            f"Invalid lifecycle transition for agent '{agent_id}': "
            f"'{current_state}' -> '{target_state}'"
        )
        self.agent_id = agent_id
        self.current_state = current_state
        self.target_state = target_state


class TopologyViolationError(SwarmDomainError):
    """Raised when a topology configuration or graph evaluation is invalid."""


class PluginError(SwarmDomainError):
    """Raised when plugin discovery, registration, or config validation fails."""


class SharedStateError(SwarmDomainError):
    """Raised when a shared-state operation violates domain invariants."""


class InvalidRunTransitionError(SwarmDomainError):
    """Raised when a run lifecycle transition violates the run state machine (arch §7)."""

    def __init__(self, run_id: str, current_state: str, target_state: str) -> None:
        super().__init__(
            f"Invalid lifecycle transition for run '{run_id}': "
            f"'{current_state}' -> '{target_state}'"
        )
        self.run_id = run_id
        self.current_state = current_state
        self.target_state = target_state


class EvaluatorIdentityError(SwarmDomainError):
    """Raised when a candidate author attempts to act as its own evaluator (arch §1.2 #4)."""

    def __init__(
        self,
        evaluator_id: str,
        candidate_id: str | None = None,
        author_id: str | None = None,
        *,
        reason: str | None = None,
    ) -> None:
        msg = (
            reason
            if reason is not None
            else (
                f"Producer-evaluator firewall violation: evaluator '{evaluator_id}' "
                f"cannot verify candidate '{candidate_id}' authored by '{author_id}'"
            )
        )
        super().__init__(msg)
        self.evaluator_id = evaluator_id
        self.candidate_id = candidate_id
        self.author_id = author_id


class TruthInvariantViolationError(SwarmDomainError):
    """Raised when a truth-based decision lacks independent constraint verification."""


__all__ = [
    "AuthorizationError",
    "BlobNotFoundError",
    "BusOnlyMutationError",
    "EnvelopeValidationError",
    "EvaluatorIdentityError",
    "EventSchemaCompatibilityError",
    "HarnessDriverError",
    "InternalPrincipalRequiredError",
    "InvalidAgentTransitionError",
    "InvalidParamsError",
    "InvalidRunTransitionError",
    "PluginError",
    "SequenceConflictError",
    "SessionBlockedError",
    "SessionError",
    "SessionNotFoundError",
    "SessionNotReadyError",
    "SessionTransportError",
    "SharedStateError",
    "StaleRevisionError",
    "StorageError",
    "SwarmDomainError",
    "TopologyViolationError",
    "TruthInvariantViolationError",
    "UnknownPrimitiveError",
]
