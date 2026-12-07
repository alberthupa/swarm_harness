"""Resource governor: hard-budget headroom check before provider dispatch (M6-T4, ADR 0012 §4).

Implements the `BudgetHook` port consulted by the AuthorityGuard. Every primitive that would put
work on a provider (spawn, restart, reroute, send, nudge) must leave room for `reserve` under the
run's hard limits; retries and reroutes are charged to the same run budget, so a flaky provider
cannot drain it silently. Observed `agent.usage` reconciles the projection the check reads.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from swarm_harness.core.domain import (
    AuthorityStateView,
    BudgetCheckResult,
    Envelope,
    PrimitiveSpec,
    RunId,
    RunProjectionSet,
)

PROVIDER_DISPATCH_PRIMITIVES: frozenset[str] = frozenset(
    {
        "agent.spawn",
        "agents.expand",
        "agent.restart",
        "pairing.replace",
        "agent.send",
        "agent.nudge",
    }
)


@dataclass(frozen=True, slots=True)
class BudgetReserve:
    """Headroom reserved per provider dispatch (zero = only refuse once a limit is reached)."""

    tokens: int = 0
    cost_usd: float = 0.0
    turns: int = 0


class ResourceGovernor:
    """`BudgetHook` reading the run's budget projection (late-bound to the bus state store)."""

    def __init__(self, reserve: BudgetReserve | None = None) -> None:
        self._reserve = reserve or BudgetReserve()
        self._projections: Callable[[RunId], RunProjectionSet] | None = None

    def bind(self, projections: Callable[[RunId], RunProjectionSet]) -> None:
        self._projections = projections

    def check_budget(
        self,
        envelope: Envelope,
        spec: PrimitiveSpec,
        state: AuthorityStateView,
    ) -> BudgetCheckResult:
        del state
        if spec.name not in PROVIDER_DISPATCH_PRIMITIVES or self._projections is None:
            return BudgetCheckResult(allowed=True)
        budget = self._projections(envelope.run_id).budget
        r = self._reserve
        if (
            budget.max_tokens is not None
            and budget.used_total_tokens + r.tokens >= budget.max_tokens
        ):
            return BudgetCheckResult(
                allowed=False,
                reason=(
                    f"token budget exhausted ({budget.used_total_tokens}+{r.tokens} reserve "
                    f">= {budget.max_tokens}); refusing '{spec.name}'"
                ),
            )
        if (
            budget.max_cost_usd is not None
            and budget.used_cost_usd + r.cost_usd >= budget.max_cost_usd
        ):
            return BudgetCheckResult(
                allowed=False,
                reason=(
                    f"cost budget exhausted (${budget.used_cost_usd:.4f}+${r.cost_usd:.4f} reserve "
                    f">= ${budget.max_cost_usd:.4f}); refusing '{spec.name}'"
                ),
            )
        if budget.max_turns is not None and budget.used_turns + r.turns >= budget.max_turns:
            return BudgetCheckResult(
                allowed=False,
                reason=(
                    f"turn budget exhausted ({budget.used_turns}+{r.turns} reserve "
                    f">= {budget.max_turns}); refusing '{spec.name}'"
                ),
            )
        return BudgetCheckResult(allowed=True)


__all__ = [
    "PROVIDER_DISPATCH_PRIMITIVES",
    "BudgetReserve",
    "ResourceGovernor",
]
