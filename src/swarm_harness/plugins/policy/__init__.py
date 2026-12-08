"""Control-policy dimension plugins (M5-T3, arch_summary.md §9, §11.3)."""

from swarm_harness.plugins.policy.hybrid import (
    DEFAULT_AGENT_PROPOSAL_ALLOWLIST,
    HybridControlPolicy,
)
from swarm_harness.plugins.policy.limits import (
    DEFAULT_LIMIT_LADDERS,
    KNOWN_LIMIT_RUNGS,
    LimitLadder,
    continuation_prompt,
)
from swarm_harness.plugins.policy.recovery import DEFAULT_LADDERS, KNOWN_RUNGS, RecoveryLadder
from swarm_harness.plugins.policy.rule_table import (
    DEFAULT_ADAPTIVE_RULES,
    DIAGNOSTIC_ADAPTIVE_RULES,
    PolicyRule,
    RuleTableControlPolicy,
    evaluate_rule_table,
)
from swarm_harness.plugins.policy.static import StaticPhaseScriptPolicy


def create_builtin_policy_plugins() -> tuple[
    StaticPhaseScriptPolicy,
    RuleTableControlPolicy,
    HybridControlPolicy,
]:
    """Instantiate all built-in M5 control-policy plugins."""
    return (
        StaticPhaseScriptPolicy(),
        RuleTableControlPolicy(),
        HybridControlPolicy(),
    )


__all__ = [
    "DEFAULT_ADAPTIVE_RULES",
    "DEFAULT_AGENT_PROPOSAL_ALLOWLIST",
    "DEFAULT_LADDERS",
    "DEFAULT_LIMIT_LADDERS",
    "DIAGNOSTIC_ADAPTIVE_RULES",
    "KNOWN_LIMIT_RUNGS",
    "KNOWN_RUNGS",
    "HybridControlPolicy",
    "LimitLadder",
    "PolicyRule",
    "RecoveryLadder",
    "RuleTableControlPolicy",
    "StaticPhaseScriptPolicy",
    "continuation_prompt",
    "create_builtin_policy_plugins",
    "evaluate_rule_table",
]
