"""Authority model domain types (arch_summary.md §8.4)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, runtime_checkable

from swarm_harness.core.domain.actor import ActorKind
from swarm_harness.core.domain.primitives import Envelope
from swarm_harness.core.domain.registry import PermissionRule, PrimitiveSpec


class ApprovalMode(StrEnum):
    """Run-level approval mode controlling structural primitives (D4, §8.4)."""

    AUTONOMOUS = "autonomous"
    SUPERVISED = "supervised"
    MANUAL = "manual"


class AuthOutcome(StrEnum):
    """Three-valued authorization outcome returned by the authority guard."""

    ALLOW = "allow"
    DENY = "deny"
    PENDING = "pending"


@dataclass(frozen=True, slots=True)
class AuthDecision:
    """Result of authorizing a validated envelope against state and policy."""

    outcome: AuthOutcome
    reason: str
    code: str

    @property
    def is_allowed(self) -> bool:
        return self.outcome is AuthOutcome.ALLOW

    @property
    def is_pending(self) -> bool:
        return self.outcome is AuthOutcome.PENDING

    @property
    def is_denied(self) -> bool:
        return self.outcome is AuthOutcome.DENY


@dataclass(frozen=True, slots=True)
class BudgetCheckResult:
    """Outcome from the optional resource-governor budget hook."""

    allowed: bool
    reason: str = ""


@runtime_checkable
class AuthorityStateView(Protocol):
    """Read-only state view injected into the authority guard (no persistence coupling)."""

    @property
    def approval_mode(self) -> ApprovalMode: ...

    @property
    def locks(self) -> frozenset[str]: ...

    @property
    def revisions(self) -> Mapping[str, int]: ...

    @property
    def actor_permission_overrides(self) -> Mapping[tuple[ActorKind, str], PermissionRule]: ...

    @property
    def operator_denied_primitives(self) -> frozenset[str]: ...


@runtime_checkable
class BudgetHook(Protocol):
    """Port hook for budget/resource enforcement during authority evaluation."""

    def check_budget(
        self,
        envelope: Envelope,
        spec: PrimitiveSpec,
        state: AuthorityStateView,
    ) -> BudgetCheckResult: ...


__all__ = [
    "ApprovalMode",
    "AuthDecision",
    "AuthOutcome",
    "AuthorityStateView",
    "BudgetCheckResult",
    "BudgetHook",
]
