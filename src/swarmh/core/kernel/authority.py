"""Authority guard enforcing actor rights, approval modes, locks, and budgets (M1-T3, M1-T7)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from swarmh.core.domain.actor import ActorKind
from swarmh.core.domain.authority import (
    ApprovalMode,
    AuthDecision,
    AuthorityStateView,
    AuthOutcome,
    BudgetHook,
)
from swarmh.core.domain.primitives import Envelope, PrimitiveMode
from swarmh.core.domain.registry import PermissionRule, PrimitiveSpec

_USER_BUDGET_BYPASS_PRIMITIVES: frozenset[str] = frozenset(
    {
        "budget.set",
        "budget.show",
        "run.pause",
        "run.resume",
        "run.status",
        "run.terminate",
    }
)


@dataclass(frozen=True, slots=True)
class InMemoryAuthorityStateView:
    """Immutable read-only state view injected into AuthorityGuard."""

    approval_mode: ApprovalMode = ApprovalMode.SUPERVISED
    locks: frozenset[str] = frozenset()
    revisions: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({}))
    actor_permission_overrides: Mapping[tuple[ActorKind, str], PermissionRule] = field(
        default_factory=lambda: MappingProxyType({})
    )
    operator_denied_primitives: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if not isinstance(self.revisions, MappingProxyType):
            object.__setattr__(self, "revisions", MappingProxyType(dict(self.revisions)))
        if not isinstance(self.actor_permission_overrides, MappingProxyType):
            object.__setattr__(
                self,
                "actor_permission_overrides",
                MappingProxyType(dict(self.actor_permission_overrides)),
            )


class AuthorityGuard:
    """Stateless D4 authority evaluator operating strictly on an injected read-only state view."""

    def authorize(
        self,
        envelope: Envelope,
        spec: PrimitiveSpec,
        state: AuthorityStateView,
        *,
        budget_hook: BudgetHook | None = None,
        approved: bool = False,
    ) -> AuthDecision:
        """Authorize `envelope`.

        `approved=True` re-authorizes a command a user/operator (or the supervised timeout)
        granted: the approval satisfies the approval-mode step only. Rights, operator delegation,
        locks set since the proposal, and the budget are all checked again (ADR 0016).
        """
        actor_kind = envelope.actor.kind

        # 1. Internal service-principal gate (arch §8.3, M1-T7)
        if spec.internal_only:
            if actor_kind is not ActorKind.SERVICE:
                return AuthDecision(
                    outcome=AuthOutcome.DENY,
                    reason=(
                        f"Primitive '{spec.name}' is internal-only and requires a service "
                        f"principal, got '{actor_kind.value}'"
                    ),
                    code="internal_principal_required",
                )
            if not spec.allowed_service_principals:
                return AuthDecision(
                    outcome=AuthOutcome.DENY,
                    reason=(
                        f"Internal primitive '{spec.name}' has no bound service principals "
                        "configured (fail-closed)"
                    ),
                    code="service_principal_not_configured",
                )
            if envelope.actor.id not in spec.allowed_service_principals:
                return AuthDecision(
                    outcome=AuthOutcome.DENY,
                    reason=(
                        f"Service principal '{envelope.actor.id}' is not authorized for "
                        f"internal primitive '{spec.name}'"
                    ),
                    code="service_principal_not_allowed",
                )
            return AuthDecision(
                outcome=AuthOutcome.ALLOW,
                reason=f"Authorized internal primitive '{spec.name}' for service principal",
                code="internal_service_allowed",
            )

        if actor_kind is ActorKind.SERVICE:
            return AuthDecision(
                outcome=AuthOutcome.DENY,
                reason=(
                    f"Service principal '{envelope.actor.id}' cannot invoke non-internal "
                    f"primitive '{spec.name}'"
                ),
                code="service_cannot_call_non_internal",
            )

        # 2. Operator delegation restrictions (arch §8.4)
        if actor_kind is ActorKind.OPERATOR and spec.name in state.operator_denied_primitives:
            return AuthDecision(
                outcome=AuthOutcome.DENY,
                reason=f"Operator is not delegated permission for '{spec.name}'",
                code="operator_not_delegated",
            )

        # 3. Dimension locks: immutable for all non-user actors (arch §8.4).
        #    A non-user actor may neither mutate a locked dimension nor clear its lock.
        if actor_kind is not ActorKind.USER:
            if spec.lock_dimension is not None and spec.lock_dimension in state.locks:
                return AuthDecision(
                    outcome=AuthOutcome.DENY,
                    reason=(
                        f"Dimension '{spec.lock_dimension}' is locked; non-user actor "
                        f"'{actor_kind.value}' cannot invoke '{spec.name}'"
                    ),
                    code="dimension_locked",
                )
            if spec.name == "lock.clear":
                target_dim = envelope.params.get("dimension")
                if isinstance(target_dim, str) and target_dim in state.locks:
                    return AuthDecision(
                        outcome=AuthOutcome.DENY,
                        reason=(
                            f"Dimension '{target_dim}' is locked; only the user may clear "
                            f"locks (actor='{actor_kind.value}')"
                        ),
                        code="dimension_locked",
                    )

        # 4. Budget / resource governor hook (arch §8.4: enforced for all actors; user can raise
        #    budget or terminate/inspect run).
        if budget_hook is not None and not (
            actor_kind is ActorKind.USER and spec.name in _USER_BUDGET_BYPASS_PRIMITIVES
        ):
            budget_res = budget_hook.check_budget(envelope, spec, state)
            if not budget_res.allowed:
                return AuthDecision(
                    outcome=AuthOutcome.DENY,
                    reason=budget_res.reason or f"Budget limit exceeded for '{spec.name}'",
                    code="budget_exceeded",
                )

        # 5. Actor-class rights & approval mode (arch §8.4)
        override = state.actor_permission_overrides.get((actor_kind, spec.name))
        rule = (
            override
            if override is not None
            else spec.default_permissions.get(actor_kind, PermissionRule.DENY)
        )

        if rule is PermissionRule.DENY:
            return AuthDecision(
                outcome=AuthOutcome.DENY,
                reason=f"Actor class '{actor_kind.value}' is not permitted to call '{spec.name}'",
                code="actor_not_permitted",
            )

        if rule is PermissionRule.ALLOW:
            return AuthDecision(
                outcome=AuthOutcome.ALLOW,
                reason=f"Actor class '{actor_kind.value}' allowed for '{spec.name}'",
                code="allowed",
            )

        # PermissionRule.BY_MODE: governed by run approval mode
        if approved:
            return AuthDecision(
                outcome=AuthOutcome.ALLOW,
                reason=f"Primitive '{spec.name}' executed after approval",
                code="approved",
            )
        if state.approval_mode is ApprovalMode.AUTONOMOUS:
            return AuthDecision(
                outcome=AuthOutcome.ALLOW,
                reason=f"Structural primitive '{spec.name}' auto-allowed in autonomous mode",
                code="autonomous_allowed",
            )

        if state.approval_mode is ApprovalMode.SUPERVISED:
            return AuthDecision(
                outcome=AuthOutcome.PENDING,
                reason=f"Structural primitive '{spec.name}' requires approval in supervised mode",
                code="approval_required",
            )

        # ApprovalMode.MANUAL: only user changes structure; swarm/policy may only propose.
        if envelope.mode is PrimitiveMode.PROPOSAL:
            return AuthDecision(
                outcome=AuthOutcome.PENDING,
                reason=f"Proposal '{spec.name}' queued for user approval in manual mode",
                code="manual_proposal_pending",
            )
        return AuthDecision(
            outcome=AuthOutcome.DENY,
            reason=(
                f"Direct command '{spec.name}' denied in manual mode; "
                "only proposals are accepted from non-user actors"
            ),
            code="manual_mode_user_only",
        )


__all__ = ["AuthorityGuard", "InMemoryAuthorityStateView"]
