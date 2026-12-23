"""Control-policy dimension plugins (M5-T3, arch_summary.md §9, §11.3)."""

from swarmh.plugins.policy.hybrid import (
    DEFAULT_AGENT_PROPOSAL_ALLOWLIST,
    HybridControlPolicy,
)
from swarmh.plugins.policy.limits import (
    DEFAULT_LIMIT_LADDERS,
    KNOWN_LIMIT_RUNGS,
    LimitLadder,
    continuation_prompt,
)
from swarmh.plugins.policy.pruning import EarlyPruningConfig, EarlyPruningPolicy
from swarmh.plugins.policy.recovery import DEFAULT_LADDERS, KNOWN_RUNGS, RecoveryLadder
from swarmh.plugins.policy.rule_table import (
    DEFAULT_ADAPTIVE_RULES,
    DIAGNOSTIC_ADAPTIVE_RULES,
    PolicyRule,
    RuleTableControlPolicy,
    compile_genome_transition_rules,
    evaluate_rule_table,
)
from swarmh.plugins.policy.static import StaticPhaseScriptPolicy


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
    "EarlyPruningConfig",
    "EarlyPruningPolicy",
    "HybridControlPolicy",
    "LimitLadder",
    "PolicyRule",
    "RecoveryLadder",
    "RuleTableControlPolicy",
    "StaticPhaseScriptPolicy",
    "compile_genome_transition_rules",
    "continuation_prompt",
    "create_builtin_policy_plugins",
    "evaluate_rule_table",
]
