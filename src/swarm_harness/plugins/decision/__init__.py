"""Decision-protocol dimension plugins (M5-T4, arch_summary.md §9, §11.2)."""

from swarm_harness.core.domain import PluginInterface
from swarm_harness.plugins.decision.builtin import (
    BestOfNDecisionPlugin,
    MajorityDecisionPlugin,
    NoneDecisionPlugin,
    TruthWinsDecisionPlugin,
    UnanimityDecisionPlugin,
    create_builtin_decision_plugins,
)
from swarm_harness.plugins.decision.extended import (
    AgenticSubrunDecisionPlugin,
    ArgumentBasedDecisionPlugin,
    DelegatedDecisionPlugin,
    ParetoDecisionPlugin,
    SatisficingDecisionPlugin,
    WeightedDecisionPlugin,
    create_m9_decision_plugins,
    grounded_extension,
)


def create_all_decision_plugins() -> tuple[PluginInterface, ...]:
    """Every built-in decision protocol: the v1 five plus the M9 six (arch §11.2)."""
    return (*create_builtin_decision_plugins(), *create_m9_decision_plugins())


__all__ = [
    "AgenticSubrunDecisionPlugin",
    "ArgumentBasedDecisionPlugin",
    "BestOfNDecisionPlugin",
    "DelegatedDecisionPlugin",
    "MajorityDecisionPlugin",
    "NoneDecisionPlugin",
    "ParetoDecisionPlugin",
    "SatisficingDecisionPlugin",
    "TruthWinsDecisionPlugin",
    "UnanimityDecisionPlugin",
    "WeightedDecisionPlugin",
    "create_all_decision_plugins",
    "create_builtin_decision_plugins",
    "create_m9_decision_plugins",
    "grounded_extension",
]
