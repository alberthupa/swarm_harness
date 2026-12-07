"""Decision-protocol dimension plugins (M5-T4, arch_summary.md §9, §11.2)."""

from swarm_harness.plugins.decision.builtin import (
    BestOfNDecisionPlugin,
    MajorityDecisionPlugin,
    NoneDecisionPlugin,
    TruthWinsDecisionPlugin,
    UnanimityDecisionPlugin,
    create_builtin_decision_plugins,
)

__all__ = [
    "BestOfNDecisionPlugin",
    "MajorityDecisionPlugin",
    "NoneDecisionPlugin",
    "TruthWinsDecisionPlugin",
    "UnanimityDecisionPlugin",
    "create_builtin_decision_plugins",
]
