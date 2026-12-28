"""Run-start config (JSON & YAML) and agent-spec resolution shared by every client.

`swarmh start` resolves it locally; swarmhd serves the same resolution to the web cockpit as the
read-only `run.plan` method, so the browser launches a run with exactly the primitives and
parameters the CLI would send. Stdlib-only parsing (no `yaml` import, obeying the
`clients-hold-no-authoritative-state` architecture contract in `.importlinter`). Supports JSON
and standard block/flow YAML config documents (mappings, lists of scalars or objects, nested
mappings, comments, quoted strings, booleans, numbers).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_AGENT_COUNT = 3
DEFAULT_HARNESS = "opencode"
DEFAULT_OPENCODE_MODEL = "openrouter/~deepseek/deepseek-flash-latest"
DEFAULT_INTERACTION = "independent_exploration"
DEFAULT_DECISION = "majority"
DEFAULT_EVALUATED_DECISION = "best_of_n"
DEFAULT_CONTROL_POLICY = "rule_table"
DEFAULT_PERMISSION_PROFILE = "auto_workspace"
DEFAULT_INTAKE_MODE = "fast"
VALID_INTAKE_MODES: tuple[str, ...] = ("fast", "agent", "off")
_MANUAL_POLICY_SENTINELS: frozenset[str] = frozenset({"none", "manual", "off", ""})
VALID_PERMISSION_PROFILES: frozenset[str] = frozenset(
    {"default", "read_only", "workspace_write", "auto_workspace", "full_access"}
)
_KNOWN_EFFORTS: frozenset[str] = frozenset(
    {"off", "minimal", "low", "medium", "high", "xhigh", "max"}
)
_LEAD_ROLES: frozenset[str] = frozenset({"hub", "lead", "root", "delegator", "orchestrator"})
_EVALUATOR_DECISIONS: frozenset[str] = frozenset(
    {"best_of_n", "truth_wins", "pareto", "satisficing"}
)
_VOTE_DECISIONS: frozenset[str] = frozenset({"majority", "unanimity", "weighted"})
_DECISION_ALIASES: Mapping[str, str] = {"consensus": "unanimity"}
_ISOLATED_SAFE_INTERACTIONS: frozenset[str] = frozenset({"independent_exploration", "competition"})


def _decision_evaluators(
    evaluators: Sequence[Mapping[str, Any]] | None,
) -> tuple[Mapping[str, Any], ...]:
    """Return only evaluators eligible for decision gating (excludes `checkpoints_only`)."""
    if not evaluators:
        return ()
    return tuple(
        entry for entry in evaluators if str(entry.get("usage", "")).strip() != "checkpoints_only"
    )


def _diag(severity: str, code: str, message: str, suggestion: str = "") -> dict[str, str]:
    out = {"severity": severity, "code": code, "message": message}
    if suggestion:
        out["suggestion"] = suggestion
    return out


def _terminate_on_accepted_rule() -> dict[str, Any]:
    return {
        "name": "accepted_decision_to_terminate",
        "event_type": "decision.completed",
        "when": {"decision_accepted": True},
        "actions": [
            {
                "primitive": "run.terminate",
                "params": {
                    "outcome": "accepted",
                    "selected_candidate_id": "$selected_candidate_id",
                    "reason": "Decision protocol accepted candidate",
                },
            },
        ],
        "once": True,
        "justification": "Decision protocol accepted a candidate; terminate run cleanly",
    }


def _default_rules_for(
    *,
    topology: str,
    interaction: str,
    decision: str,
    has_evaluators: bool,
    lead: str | None,
) -> list[dict[str, Any]]:
    """Build dimension-aware `rule_table` rules covering all 10 interactions x 11 decisions."""
    del topology
    if interaction == "delegation":
        synth_cfg: dict[str, Any] = {
            "min_parents": 1,
            "required_parents": "$task_ids",
        }
        if lead:
            synth_cfg["synthesizer"] = lead
        rules: list[dict[str, Any]] = [
            {
                "name": "delegation_to_lead_synthesis",
                "event_type": "phase.exit_condition_met",
                "when": {"interaction_protocol": "delegation"},
                "actions": [
                    {
                        "primitive": "interaction.switch",
                        "params": {"protocol": "synthesis", "config": synth_cfg},
                    },
                ],
                "once": True,
                "justification": (
                    "All delegated subtasks resolved; orchestrator synthesizes integrated candidate"
                ),
            },
        ]
        if has_evaluators and decision in _EVALUATOR_DECISIONS:
            rules.extend(
                [
                    {
                        "name": "synthesis_to_evaluate",
                        "event_type": "phase.exit_condition_met",
                        "when": {"interaction_protocol": "synthesis"},
                        "actions": [
                            {
                                "primitive": "evaluation.request",
                                "params": {
                                    "category": "artifact",
                                    "candidate_ids": ["$candidate_id"],
                                },
                            },
                        ],
                        "once": True,
                        "justification": "Synthesized candidate ready; run independent evaluation",
                    },
                    {
                        "name": "artifact_eval_to_decision",
                        "event_type": "evaluation.completed",
                        "when": {"payload_equals": {"category": "artifact"}},
                        "actions": [
                            {
                                "primitive": "decision.request",
                                "params": {"reason": "evaluation_completed"},
                            },
                        ],
                        "once": False,
                        "justification": "Independent evaluation completed; run decision protocol",
                    },
                ]
            )
        elif decision in _VOTE_DECISIONS:
            rules.extend(
                [
                    {
                        "name": "synthesis_to_peer_review",
                        "event_type": "phase.exit_condition_met",
                        "when": {"interaction_protocol": "synthesis"},
                        "actions": [
                            {
                                "primitive": "topology.reconfigure",
                                "params": {"graph": "blackboard"},
                            },
                            {
                                "primitive": "interaction.switch",
                                "params": {
                                    "protocol": "peer_review",
                                    "config": {
                                        "candidate_ids": ["$candidate_id"],
                                        "count_author_approval": True,
                                    },
                                },
                            },
                        ],
                        "once": True,
                        "justification": (
                            "Orchestrator synthesis ready; open blackboard peer review for voting"
                        ),
                    },
                    {
                        "name": "peer_review_to_decision",
                        "event_type": "phase.exit_condition_met",
                        "when": {"interaction_protocol": "peer_review"},
                        "actions": [
                            {
                                "primitive": "decision.request",
                                "params": {
                                    "candidate_ids": ["$candidate_id"],
                                    "reason": "peer_review_completed",
                                },
                            },
                        ],
                        "once": False,
                        "justification": "Peer review completed; run vote decision protocol",
                    },
                ]
            )
        else:
            rules.append(
                {
                    "name": "synthesis_to_decision",
                    "event_type": "phase.exit_condition_met",
                    "when": {"interaction_protocol": "synthesis"},
                    "actions": [
                        {
                            "primitive": "decision.request",
                            "params": {
                                "candidate_ids": ["$candidate_id"],
                                "reason": "delegation_synthesis_completed",
                            },
                        },
                    ],
                    "once": False,
                    "justification": "Orchestrator synthesis published; invoke decision protocol",
                }
            )
        rules.extend(
            [
                {
                    "name": "decision_failed_to_escalate",
                    "event_type": "decision.completed",
                    "when": {"decision_accepted": False},
                    "actions": [
                        {
                            "primitive": "escalate",
                            "params": {
                                "reason": (
                                    "Decision protocol did not accept a candidate after "
                                    "hierarchical delegation; human review required"
                                ),
                                "severity": "warning",
                            },
                        },
                    ],
                    "once": True,
                    "justification": "Hierarchical decision did not accept a candidate; escalate",
                },
                _terminate_on_accepted_rule(),
            ]
        )
        return rules

    if interaction == "competition":
        rules = []
        if has_evaluators and decision in _EVALUATOR_DECISIONS:
            rules.extend(
                [
                    {
                        "name": "competition_to_evaluate",
                        "event_type": "phase.exit_condition_met",
                        "when": {"interaction_protocol": "competition"},
                        "actions": [
                            {
                                "primitive": "evaluation.request",
                                "params": {
                                    "category": "artifact",
                                    "candidate_ids": "$candidate_ids",
                                },
                            },
                        ],
                        "once": True,
                        "justification": "Competition entries complete; evaluate independently",
                    },
                    {
                        "name": "artifact_eval_to_decision",
                        "event_type": "evaluation.completed",
                        "when": {"payload_equals": {"category": "artifact"}},
                        "actions": [
                            {
                                "primitive": "decision.request",
                                "params": {"reason": "evaluation_completed"},
                            },
                        ],
                        "once": False,
                        "justification": "Evaluation completed; run decision protocol",
                    },
                ]
            )
        elif decision in {"delegated", "agentic_subrun", "none"}:
            rules.append(
                {
                    "name": "competition_to_decision",
                    "event_type": "phase.exit_condition_met",
                    "when": {"interaction_protocol": "competition"},
                    "actions": [
                        {
                            "primitive": "decision.request",
                            "params": {
                                "candidate_ids": "$candidate_ids",
                                "reason": "competition_completed",
                            },
                        },
                    ],
                    "once": False,
                    "justification": "Competition complete; invoke decision protocol",
                }
            )
        else:
            rules.extend(
                [
                    {
                        "name": "competition_to_peer_review",
                        "event_type": "phase.exit_condition_met",
                        "when": {"interaction_protocol": "competition"},
                        "actions": [
                            {
                                "primitive": "topology.reconfigure",
                                "params": {"graph": "blackboard"},
                            },
                            {
                                "primitive": "interaction.switch",
                                "params": {"protocol": "peer_review"},
                            },
                        ],
                        "once": True,
                        "justification": "Competition entries ready; transition to peer review",
                    },
                    {
                        "name": "peer_review_to_decision",
                        "event_type": "phase.exit_condition_met",
                        "when": {"interaction_protocol": "peer_review"},
                        "actions": [
                            {
                                "primitive": "decision.request",
                                "params": {"reason": "peer_review_completed"},
                            },
                        ],
                        "once": False,
                        "justification": "Peer review completed; run decision protocol",
                    },
                ]
            )
        rules.extend(
            [
                {
                    "name": "decision_failed_to_escalate",
                    "event_type": "decision.completed",
                    "when": {"decision_accepted": False},
                    "actions": [
                        {
                            "primitive": "escalate",
                            "params": {
                                "reason": "Competition decision did not select a winner",
                                "severity": "warning",
                            },
                        },
                    ],
                    "once": True,
                    "justification": "Competition decision unresolved; escalate",
                },
                _terminate_on_accepted_rule(),
            ]
        )
        return rules

    if interaction == "blackboard_collaboration":
        return [
            {
                "name": "blackboard_collab_to_decision",
                "event_type": "phase.exit_condition_met",
                "when": {"interaction_protocol": "blackboard_collaboration"},
                "actions": [
                    {
                        "primitive": "decision.request",
                        "params": {"reason": "integration_smoke_passed"},
                    },
                ],
                "once": False,
                "justification": "Integration smoke passed; run decision protocol",
            },
            {
                "name": "decision_failed_to_escalate",
                "event_type": "decision.completed",
                "when": {"decision_accepted": False},
                "actions": [
                    {
                        "primitive": "escalate",
                        "params": {
                            "reason": "Blackboard collaboration decision did not accept",
                            "severity": "warning",
                        },
                    },
                ],
                "once": True,
                "justification": "Decision unresolved after blackboard collaboration; escalate",
            },
            _terminate_on_accepted_rule(),
        ]

    if interaction == "negotiation":
        rules = []
        if decision in _VOTE_DECISIONS:
            rules.extend(
                [
                    {
                        "name": "negotiation_to_peer_review",
                        "event_type": "phase.exit_condition_met",
                        "when": {"interaction_protocol": "negotiation"},
                        "actions": [
                            {
                                "primitive": "topology.reconfigure",
                                "params": {"graph": "blackboard"},
                            },
                            {
                                "primitive": "interaction.switch",
                                "params": {
                                    "protocol": "peer_review",
                                    "config": {"candidate_ids": "$candidate_ids"},
                                },
                            },
                        ],
                        "once": True,
                        "justification": "Compromise reached; confirm via peer review",
                    },
                    {
                        "name": "peer_review_to_decision",
                        "event_type": "phase.exit_condition_met",
                        "when": {"interaction_protocol": "peer_review"},
                        "actions": [
                            {
                                "primitive": "decision.request",
                                "params": {"reason": "peer_review_completed"},
                            },
                        ],
                        "once": False,
                        "justification": "Peer review completed; run decision protocol",
                    },
                ]
            )
        else:
            rules.append(
                {
                    "name": "negotiation_to_decision",
                    "event_type": "phase.exit_condition_met",
                    "when": {"interaction_protocol": "negotiation"},
                    "actions": [
                        {
                            "primitive": "decision.request",
                            "params": {
                                "candidate_ids": "$candidate_ids",
                                "reason": "negotiation_compromise_reached",
                            },
                        },
                    ],
                    "once": False,
                    "justification": "Negotiation reached compromise; invoke decision protocol",
                }
            )
        rules.extend(
            [
                {
                    "name": "decision_failed_to_escalate",
                    "event_type": "decision.completed",
                    "when": {"decision_accepted": False},
                    "actions": [
                        {
                            "primitive": "escalate",
                            "params": {
                                "reason": "Negotiation decision did not select a winner",
                                "severity": "warning",
                            },
                        },
                    ],
                    "once": True,
                    "justification": "Decision unresolved after negotiation; escalate",
                },
                _terminate_on_accepted_rule(),
            ]
        )
        return rules

    if interaction == "adversarial_reasoning":
        rules = []
        if has_evaluators and decision in _EVALUATOR_DECISIONS:
            rules.extend(
                [
                    {
                        "name": "adversarial_to_evaluate",
                        "event_type": "phase.exit_condition_met",
                        "when": {"interaction_protocol": "adversarial_reasoning"},
                        "actions": [
                            {
                                "primitive": "evaluation.request",
                                "params": {
                                    "category": "artifact",
                                    "candidate_ids": "$candidate_ids",
                                },
                            },
                        ],
                        "once": True,
                        "justification": "Adversarial suite complete; run independent evaluation",
                    },
                    {
                        "name": "artifact_eval_to_decision",
                        "event_type": "evaluation.completed",
                        "when": {"payload_equals": {"category": "artifact"}},
                        "actions": [
                            {
                                "primitive": "decision.request",
                                "params": {"reason": "evaluation_completed"},
                            },
                        ],
                        "once": False,
                        "justification": "Evaluation completed; run decision protocol",
                    },
                ]
            )
        elif decision in {"argument_based", "delegated", "agentic_subrun", "none"}:
            rules.append(
                {
                    "name": "adversarial_to_decision",
                    "event_type": "phase.exit_condition_met",
                    "when": {"interaction_protocol": "adversarial_reasoning"},
                    "actions": [
                        {
                            "primitive": "decision.request",
                            "params": {
                                "candidate_ids": "$candidate_ids",
                                "reason": "adversarial_suite_completed",
                            },
                        },
                    ],
                    "once": False,
                    "justification": "Adversarial suite complete; invoke decision protocol",
                }
            )
        else:
            rules.extend(
                [
                    {
                        "name": "adversarial_to_peer_review",
                        "event_type": "phase.exit_condition_met",
                        "when": {"interaction_protocol": "adversarial_reasoning"},
                        "actions": [
                            {
                                "primitive": "topology.reconfigure",
                                "params": {"graph": "blackboard"},
                            },
                            {
                                "primitive": "interaction.switch",
                                "params": {"protocol": "peer_review"},
                            },
                        ],
                        "once": True,
                        "justification": "Adversarial suite complete; move to peer review",
                    },
                    {
                        "name": "peer_review_to_decision",
                        "event_type": "phase.exit_condition_met",
                        "when": {"interaction_protocol": "peer_review"},
                        "actions": [
                            {
                                "primitive": "decision.request",
                                "params": {"reason": "peer_review_completed"},
                            },
                        ],
                        "once": False,
                        "justification": "Peer review completed; run decision protocol",
                    },
                    {
                        "name": "decision_failed_to_synthesis",
                        "event_type": "decision.completed",
                        "when": {"decision_accepted": False, "phase_count_lte": 2},
                        "actions": [
                            {
                                "primitive": "topology.reconfigure",
                                "params": {"graph": "blackboard"},
                            },
                            {
                                "primitive": "interaction.switch",
                                "params": {"protocol": "synthesis"},
                            },
                        ],
                        "once": True,
                        "justification": (
                            "Peer review decision did not reach consensus; switch to synthesis "
                            "to converge on one candidate"
                        ),
                    },
                    {
                        "name": "synthesis_to_peer_review",
                        "event_type": "phase.exit_condition_met",
                        "when": {"interaction_protocol": "synthesis"},
                        "actions": [
                            {"primitive": "decision.switch", "params": {"protocol": "unanimity"}},
                            {
                                "primitive": "interaction.switch",
                                "params": {
                                    "protocol": "peer_review",
                                    "config": {
                                        "candidate_ids": ["$candidate_id"],
                                        "count_author_approval": True,
                                    },
                                },
                            },
                        ],
                        "once": True,
                        "justification": (
                            "Synthesis candidate published; return to unanimous peer review "
                            "for final consensus"
                        ),
                    },
                ]
            )
        escalate_when: dict[str, Any] = (
            {"decision_accepted": False}
            if (
                (has_evaluators and decision in _EVALUATOR_DECISIONS)
                or decision in {"argument_based", "delegated", "agentic_subrun", "none"}
            )
            else {"decision_accepted": False, "phase_count_gte": 3}
        )
        rules.extend(
            [
                {
                    "name": "decision_failed_to_escalate",
                    "event_type": "decision.completed",
                    "when": escalate_when,
                    "actions": [
                        {
                            "primitive": "escalate",
                            "params": {
                                "reason": "Adversarial decision did not accept a winner",
                                "severity": "warning",
                            },
                        },
                    ],
                    "once": True,
                    "justification": "Decision unresolved after adversarial round; escalate",
                },
                _terminate_on_accepted_rule(),
            ]
        )
        return rules

    if interaction == "emergent":
        return [
            {
                "name": "emergent_to_proposed_action",
                "event_type": "phase.exit_condition_met",
                "when": {"interaction_protocol": "emergent"},
                "actions": [
                    {
                        "primitive": "$trigger_primitive",
                        "params": {"reason": "swarm_proposed_exit"},
                    },
                ],
                "once": True,
                "justification": "Swarm proposed closing emergent phase",
            },
            {
                "name": "artifact_eval_to_decision",
                "event_type": "evaluation.completed",
                "when": {"payload_equals": {"category": "artifact"}},
                "actions": [
                    {
                        "primitive": "decision.request",
                        "params": {"reason": "evaluation_completed"},
                    },
                ],
                "once": False,
                "justification": "Evaluation completed; run decision protocol",
            },
            {
                "name": "decision_failed_to_escalate",
                "event_type": "decision.completed",
                "when": {"decision_accepted": False},
                "actions": [
                    {
                        "primitive": "escalate",
                        "params": {
                            "reason": "Emergent decision did not accept a winner",
                            "severity": "warning",
                        },
                    },
                ],
                "once": True,
                "justification": "Decision unresolved after emergent phase; escalate",
            },
            _terminate_on_accepted_rule(),
        ]

    # Default exploration / deliberation / peer_review / synthesis rules (no evaluators):
    base = _default_no_eval_rules()
    if decision == "delegated":
        for rule in base:
            if rule["name"] == "synthesis_to_peer_review":
                rule["name"] = "synthesis_to_decision"
                rule["actions"] = [
                    {
                        "primitive": "decision.request",
                        "params": {
                            "candidate_ids": ["$candidate_id"],
                            "reason": "synthesis_completed",
                        },
                    }
                ]
                rule["justification"] = "Synthesis published; run delegated decision"
    elif decision == "none":
        base = [
            r
            for r in base
            if r["name"]
            not in {"decision_failed_to_synthesis", "synthesis_decision_failed_to_escalate"}
        ]
        for rule in base:
            if rule["name"] == "decision_failed_to_escalate":
                rule["when"] = {"decision_accepted": False}
                rule["actions"][0]["params"]["reason"] = (
                    "Decision protocol 'none' preserved all candidates without selecting a winner"
                )
    elif decision in {"argument_based", "agentic_subrun"} and interaction == "deliberation":
        for rule in base:
            if rule["name"] == "deliberation_to_peer_review":
                rule["actions"] = [
                    {
                        "primitive": "decision.request",
                        "params": {
                            "candidate_ids": "$candidate_ids",
                            "reason": "deliberation_completed",
                        },
                    }
                ]
                rule["justification"] = "Deliberation complete; invoke decision protocol"
    return base


def _default_no_eval_rules() -> list[dict[str, Any]]:
    """Adaptive `rule_table` transitions when no independent evaluators are configured.

    Drives `independent_exploration` / `deliberation` -> `blackboard` + `peer_review`
    -> `decision.request` -> `run.terminate(outcome="accepted")`. If the decision does not
    accept a winner (e.g. a tie or unmet quorum), adaptively transforms the swarm into a
    `synthesis` phase to merge tied candidates into one canonical candidate, followed by a
    targeted `unanimity` peer review, and escalates to the human if consensus still fails.
    """
    return [
        {
            "name": "explore_to_peer_review",
            "event_type": "phase.exit_condition_met",
            "when": {"interaction_protocol": "independent_exploration"},
            "actions": [
                {"primitive": "topology.reconfigure", "params": {"graph": "blackboard"}},
                {"primitive": "interaction.switch", "params": {"protocol": "peer_review"}},
            ],
            "once": True,
            "justification": (
                "Exploration exit condition met; transition to blackboard peer review"
            ),
        },
        {
            "name": "deliberation_to_peer_review",
            "event_type": "phase.exit_condition_met",
            "when": {"interaction_protocol": "deliberation"},
            "actions": [
                {"primitive": "topology.reconfigure", "params": {"graph": "blackboard"}},
                {"primitive": "interaction.switch", "params": {"protocol": "peer_review"}},
            ],
            "once": True,
            "justification": (
                "Deliberation exit condition met; transition to blackboard peer review"
            ),
        },
        {
            "name": "peer_review_to_decision",
            "event_type": "phase.exit_condition_met",
            "when": {"interaction_protocol": "peer_review"},
            "actions": [
                {
                    "primitive": "decision.request",
                    "params": {"reason": "peer_review_completed"},
                },
            ],
            "once": False,
            "justification": "Peer review exit condition met; run decision protocol",
        },
        {
            "name": "decision_failed_to_synthesis",
            "event_type": "decision.completed",
            "when": {"decision_accepted": False, "phase_count_lte": 2},
            "actions": [
                {"primitive": "topology.reconfigure", "params": {"graph": "blackboard"}},
                {"primitive": "interaction.switch", "params": {"protocol": "synthesis"}},
            ],
            "once": True,
            "justification": (
                "Decision did not accept a single winner; switch to synthesis to merge candidates"
            ),
        },
        {
            "name": "synthesis_to_peer_review",
            "event_type": "phase.exit_condition_met",
            "when": {"interaction_protocol": "synthesis"},
            "actions": [
                {"primitive": "decision.switch", "params": {"protocol": "unanimity"}},
                {
                    "primitive": "interaction.switch",
                    "params": {
                        "protocol": "peer_review",
                        "config": {
                            "candidate_ids": ["$candidate_id"],
                            "count_author_approval": True,
                        },
                    },
                },
            ],
            "once": True,
            "justification": (
                "Synthesis candidate published; switch to unanimous peer review on the synthesis"
            ),
        },
        {
            "name": "decision_failed_to_escalate",
            "event_type": "decision.completed",
            "when": {"decision_accepted": False, "phase_count_gte": 3},
            "actions": [
                {
                    "primitive": "escalate",
                    "params": {
                        "reason": (
                            "Decision protocol did not reach consensus after adaptive synthesis; "
                            "human intervention required"
                        ),
                        "severity": "warning",
                    },
                },
            ],
            "once": True,
            "justification": "Consensus still not reached after adaptive synthesis; escalate",
        },
        {
            "name": "synthesis_decision_failed_to_escalate",
            "event_type": "decision.completed",
            "when": {"decision_accepted": False, "interaction_protocol": "synthesis"},
            "actions": [
                {
                    "primitive": "escalate",
                    "params": {
                        "reason": (
                            "Decision protocol did not reach consensus during adaptive synthesis; "
                            "human intervention required"
                        ),
                        "severity": "warning",
                    },
                },
            ],
            "once": True,
            "justification": "Consensus failed during synthesis; escalate to human",
        },
        {
            "name": "accepted_decision_to_terminate",
            "event_type": "decision.completed",
            "when": {"decision_accepted": True},
            "actions": [
                {
                    "primitive": "run.terminate",
                    "params": {
                        "outcome": "accepted",
                        "selected_candidate_id": "$selected_candidate_id",
                        "reason": "Decision protocol accepted candidate",
                    },
                },
            ],
            "once": True,
            "justification": "Decision protocol accepted a candidate; terminate run cleanly",
        },
    ]


class RunConfigError(ValueError):
    """Raised when a run-start config file or agent spec is invalid."""


@dataclass(frozen=True, slots=True)
class StartConfig:
    """Resolved settings for `swarmh start` after merging defaults, config file, and CLI flags."""

    agents: tuple[dict[str, Any], ...]
    topology: str
    interaction: str
    decision: str
    permission_profile: str
    objective: str | None = None
    control_policy: str | None = None
    control_policy_config: Mapping[str, Any] | None = None
    evaluators: tuple[dict[str, Any], ...] | None = None
    topology_config: Mapping[str, Any] | None = None
    interaction_config: Mapping[str, Any] | None = None
    decision_config: Mapping[str, Any] | None = None
    tools: Mapping[str, Any] | None = None
    lead: str | None = None
    diagnostics: tuple[dict[str, str], ...] = ()
    bypass_permissions: bool = False
    intake_mode: str = DEFAULT_INTAKE_MODE
    rsi_adoptions: tuple[dict[str, str], ...] = ()
    field_sources: Mapping[str, str] = field(default_factory=dict)


def _extract_rsi_defaults(
    intake_mode: str,
    rsi_advice: Mapping[str, Any] | None,
) -> tuple[dict[str, str], str | None, list[dict[str, str]]]:
    """Extract adoptable `(topology, interaction, decision)` from recorded RSI advice.

    In `fast` mode:
    - If `advice.explore` is True and `suggested_transition` is valid -> source `'rsi:canary'`.
    - Else if a promoted default prior (`mode == 'default'`) exists -> source `'rsi:default'`.
    Returns `(dims_map, source_tag, candidate_adoptions)`.
    """
    if intake_mode != "fast" or not isinstance(rsi_advice, Mapping):
        return {}, None, []

    def _split_sig(sig: Any) -> dict[str, str]:
        if not isinstance(sig, str):
            return {}
        parts = [p.strip() for p in sig.split("/")]
        if len(parts) != 3 or not all(parts):
            return {}
        return {"topology": parts[0], "interaction": parts[1], "decision": parts[2]}

    if bool(rsi_advice.get("explore", False)):
        dims = _split_sig(rsi_advice.get("suggested_transition"))
        if dims:
            return dims, "rsi:canary", []

    raw_items = rsi_advice.get("items")
    items = (
        [it for it in raw_items if isinstance(it, Mapping)] if isinstance(raw_items, list) else []
    )
    suggested_ref = rsi_advice.get("suggested_ref")
    chosen_prior: Mapping[str, Any] | None = None
    for it in items:
        if (
            it.get("kind") == "prior"
            and it.get("mode") == "default"
            and suggested_ref is not None
            and it.get("ref_id") == suggested_ref
        ):
            chosen_prior = it
            break
    if chosen_prior is None:
        for it in items:
            if it.get("kind") == "prior" and it.get("mode") == "default":
                chosen_prior = it
                break
    if chosen_prior is None:
        return {}, None, []

    dims = _split_sig(chosen_prior.get("transition"))
    if not dims:
        return {}, None, []
    adoptions: list[dict[str, str]] = [
        {"kind": "prior", "ref_id": str(chosen_prior["ref_id"]), "as": "default"}
    ]
    sig = str(chosen_prior.get("transition"))
    for it in items:
        if (
            it.get("kind") == "lesson"
            and it.get("mode") == "default"
            and it.get("transition") == sig
        ):
            adoptions.append({"kind": "lesson", "ref_id": str(it["ref_id"]), "as": "default"})
    return dims, "rsi:default", adoptions


def default_model_for_harness(harness: str) -> str:
    """Return the default model string for a harness when none is explicitly requested."""
    if harness == "opencode":
        return DEFAULT_OPENCODE_MODEL
    return "default"


# ---------------------------------------------------------------------------
# Pure-stdlib JSON + YAML subset parser (no `import yaml`)
# ---------------------------------------------------------------------------


def _strip_inline_comment(text: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif (
            ch == "#" and not in_single and not in_double and (idx == 0 or text[idx - 1].isspace())
        ):
            return text[:idx].rstrip()
    return text.rstrip()


def _split_key_value(line: str) -> tuple[str, str] | None:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ":" and not in_single and not in_double:
            nxt = line[idx + 1] if idx + 1 < len(line) else ""
            if nxt == "" or nxt.isspace():
                key = _parse_scalar(line[:idx].strip())
                return str(key), line[idx + 1 :].strip()
    return None


def _parse_scalar(raw: str) -> Any:
    if raw == "":
        return ""
    if (
        (raw.startswith('"') and raw.endswith('"') and len(raw) >= 2)
        or (raw.startswith("{") and raw.endswith("}"))
        or (raw.startswith("[") and raw.endswith("]"))
    ):
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            if raw.startswith('"'):
                raise RunConfigError(f"invalid quoted string in config: {raw}") from exc
            return _parse_flow_collection(raw)
    if raw.startswith("'") and raw.endswith("'") and len(raw) >= 2:
        return raw[1:-1].replace("''", "'")
    low = raw.lower()
    if low in {"null", "~"}:
        return None
    if low == "true":
        return True
    if low == "false":
        return False
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        pass
    return raw


def _split_flow_items(inner: str) -> list[str]:
    items: list[str] = []
    buf: list[str] = []
    depth = 0
    in_single = False
    in_double = False
    escaped = False
    for ch in inner:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_double:
            buf.append(ch)
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
        elif ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
        elif not in_single and not in_double:
            if ch in "{[":
                depth += 1
                buf.append(ch)
            elif ch in "}]":
                depth -= 1
                buf.append(ch)
            elif ch == "," and depth == 0:
                items.append("".join(buf).strip())
                buf = []
            else:
                buf.append(ch)
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def _parse_flow_collection(raw: str) -> Any:
    if raw.startswith("[") and raw.endswith("]"):
        inner = raw[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part) for part in _split_flow_items(inner)]
    if raw.startswith("{") and raw.endswith("}"):
        inner = raw[1:-1].strip()
        if not inner:
            return {}
        out: dict[str, Any] = {}
        for part in _split_flow_items(inner):
            kv = _split_key_value(part)
            if kv is None:
                raise RunConfigError(f"invalid inline mapping entry in config: {part!r}")
            k, v = kv
            out[k] = _parse_scalar(v)
        return out
    return raw


def _tokenize_yaml(text: str) -> list[tuple[int, str]]:
    tokens: list[tuple[int, str]] = []
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        stripped = _strip_inline_comment(raw_line)
        if not stripped.strip() or stripped.strip() in {"---", "..."}:
            continue
        if "\t" in stripped[: len(stripped) - len(stripped.lstrip(" \t"))]:
            raise RunConfigError(f"line {lineno}: tabs are not allowed for YAML indentation")
        indent = len(stripped) - len(stripped.lstrip(" "))
        tokens.append((indent, stripped[indent:]))
    return tokens


def _parse_block(tokens: Sequence[tuple[int, str]], pos: int, min_indent: int) -> tuple[Any, int]:
    if pos >= len(tokens):
        return {}, pos
    indent, text = tokens[pos]
    if indent < min_indent:
        return {}, pos
    if text == "-" or text.startswith("- "):
        return _parse_sequence(tokens, pos, indent)
    return _parse_mapping(tokens, pos, indent)


def _parse_sequence(
    tokens: Sequence[tuple[int, str]], pos: int, seq_indent: int
) -> tuple[list[Any], int]:
    items: list[Any] = []
    while pos < len(tokens):
        indent, text = tokens[pos]
        if indent < seq_indent:
            break
        if indent > seq_indent or not (text == "-" or text.startswith("- ")):
            break
        rest = text[1:].lstrip(" ")
        pos += 1
        if not rest:
            if pos < len(tokens) and tokens[pos][0] > seq_indent:
                val, pos = _parse_block(tokens, pos, tokens[pos][0])
                items.append(val)
            else:
                items.append(None)
            continue
        kv = _split_key_value(rest)
        if kv is not None:
            item_indent = seq_indent + 2
            k, v = kv
            entry: dict[str, Any] = {}
            if v == "":
                if pos < len(tokens) and tokens[pos][0] > item_indent:
                    entry[k], pos = _parse_block(tokens, pos, tokens[pos][0])
                else:
                    entry[k] = None
            else:
                entry[k] = _parse_scalar(v)
            if pos < len(tokens) and tokens[pos][0] >= item_indent:
                more, pos = _parse_mapping(tokens, pos, tokens[pos][0])
                entry.update(more)
            items.append(entry)
        else:
            items.append(_parse_scalar(rest))
    return items, pos


def _parse_mapping(
    tokens: Sequence[tuple[int, str]], pos: int, map_indent: int
) -> tuple[dict[str, Any], int]:
    result: dict[str, Any] = {}
    while pos < len(tokens):
        indent, text = tokens[pos]
        if indent < map_indent:
            break
        if indent > map_indent:
            raise RunConfigError(f"unexpected indentation near: {text!r}")
        if text == "-" or text.startswith("- "):
            break
        kv = _split_key_value(text)
        if kv is None:
            raise RunConfigError(f"expected 'key: value' mapping entry, got: {text!r}")
        key, val_text = kv
        pos += 1
        if val_text == "":
            if pos < len(tokens) and tokens[pos][0] > map_indent:
                result[key], pos = _parse_block(tokens, pos, tokens[pos][0])
            elif (
                pos < len(tokens)
                and tokens[pos][0] == map_indent
                and tokens[pos][1].startswith("-")
            ):
                result[key], pos = _parse_sequence(tokens, pos, map_indent)
            else:
                result[key] = None
        else:
            result[key] = _parse_scalar(val_text)
    return result, pos


def parse_config_text(text: str, *, suffix: str = "") -> dict[str, Any]:
    """Parse a JSON or YAML run-config document into a dict."""
    stripped = text.lstrip()
    if not stripped:
        return {}
    if suffix.lower() == ".json" or stripped.startswith("{"):
        try:
            loaded = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise RunConfigError(f"invalid JSON config: {exc}") from exc
    else:
        tokens = _tokenize_yaml(text)
        if not tokens:
            return {}
        loaded, next_pos = _parse_block(tokens, 0, tokens[0][0])
        if next_pos < len(tokens):
            raise RunConfigError(f"unexpected trailing config content: {tokens[next_pos][1]!r}")
    if not isinstance(loaded, Mapping):
        raise RunConfigError("run config top-level document must be a JSON/YAML object")
    return dict(loaded)


def load_config_file(path: str | Path) -> dict[str, Any]:
    """Read and parse a JSON or YAML run-config file."""
    target = Path(path)
    try:
        text = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise RunConfigError(f"cannot read config file '{path}': {exc}") from exc
    return parse_config_text(text, suffix=target.suffix)


# ---------------------------------------------------------------------------
# Agent-spec parsing & StartConfig resolution
# ---------------------------------------------------------------------------


def parse_agent_spec(raw: str, counts: dict[str, int]) -> dict[str, Any]:
    """Parse one `--agent` string: HARNESS, ID:HARNESS, ID:HARNESS:MODEL[:EFFORT]."""
    text = raw.strip()
    if not text:
        raise RunConfigError("empty --agent spec")
    parts = [p.strip() for p in text.split(":")]
    if len(parts) == 1:
        harness = parts[0]
        counts[harness] = counts.get(harness, 0) + 1
        agent_id = f"{harness}-{counts[harness]}"
        model = default_model_for_harness(harness)
        effort: str | None = None
    elif len(parts) == 2:
        agent_id, harness = parts
        model = default_model_for_harness(harness)
        effort = None
    elif len(parts) == 3:
        agent_id, harness, model = parts
        effort = None
    else:
        agent_id, harness = parts[0], parts[1]
        if parts[-1] in _KNOWN_EFFORTS and len(parts) >= 4:
            effort = parts[-1]
            model = ":".join(parts[2:-1])
        else:
            effort = None
            model = ":".join(parts[2:])
    if not agent_id or not harness or not model:
        raise RunConfigError(
            f"invalid --agent spec '{raw}' (use HARNESS or ID:HARNESS[:MODEL[:EFFORT]])"
        )
    entry: dict[str, Any] = {"agent_id": agent_id, "harness": harness, "model": model}
    if effort:
        entry["effort"] = effort
    return entry


def _normalize_agent_dict(
    raw: Mapping[str, Any],
    counts: dict[str, int],
    *,
    fallback_harness: str,
    fallback_model: str | None,
    fallback_effort: str | None,
) -> dict[str, Any]:
    harness = str(raw.get("harness") or fallback_harness).strip()
    if not harness:
        raise RunConfigError("agent entry is missing 'harness'")
    raw_id = raw.get("agent_id") or raw.get("id")
    if raw_id is not None and str(raw_id).strip():
        agent_id = str(raw_id).strip()
    else:
        counts[harness] = counts.get(harness, 0) + 1
        agent_id = f"{harness}-{counts[harness]}"
    raw_model = raw.get("model")
    if raw_model is not None and str(raw_model).strip():
        model = str(raw_model).strip()
    elif fallback_model is not None:
        model = fallback_model
    else:
        model = default_model_for_harness(harness)
    entry: dict[str, Any] = {"agent_id": agent_id, "harness": harness, "model": model}
    effort = raw.get("effort") if raw.get("effort") is not None else fallback_effort
    if effort is not None and str(effort).strip():
        entry["effort"] = str(effort).strip()
    if raw.get("role") is not None and str(raw["role"]).strip():
        entry["role"] = str(raw["role"]).strip()
    if raw.get("parent") is not None and str(raw["parent"]).strip():
        entry["parent"] = str(raw["parent"]).strip()
    if raw.get("stage") is not None and not isinstance(raw["stage"], bool):
        try:
            entry["stage"] = int(raw["stage"])
        except (TypeError, ValueError) as exc:
            raise RunConfigError(f"invalid stage {raw['stage']!r} for agent '{agent_id}'") from exc
    opts: dict[str, Any] = {}
    if isinstance(raw.get("options"), Mapping):
        opts.update(dict(raw["options"]))
    if raw.get("permission_profile") is not None:
        prof = str(raw["permission_profile"]).strip()
        if prof not in VALID_PERMISSION_PROFILES:
            raise RunConfigError(
                f"invalid permission_profile '{prof}' for agent '{agent_id}' "
                f"(allowed: {sorted(VALID_PERMISSION_PROFILES)})"
            )
        opts["permission_profile"] = prof
    if opts:
        entry["options"] = opts
    return entry


def _replicate_agent(template: Mapping[str, Any], count: int) -> list[dict[str, Any]]:
    base = str(template["harness"])
    out: list[dict[str, Any]] = []
    for idx in range(1, count + 1):
        copied = dict(template)
        if isinstance(template.get("options"), Mapping):
            copied["options"] = dict(template["options"])
        copied["agent_id"] = f"{base}-{idx}"
        out.append(copied)
    return out


def _check_parents_valid(
    parents: Mapping[str, str],
    agent_ids: set[str],
) -> str | None:
    for child, parent in parents.items():
        if child not in agent_ids:
            return f"hierarchy parent mapping references unknown child agent '{child}'"
        if parent not in agent_ids:
            return f"hierarchy parent mapping references unknown parent agent '{parent}'"
        if child == parent:
            return f"hierarchy agent '{child}' cannot be its own parent"
    for node in parents:
        seen: set[str] = {node}
        cur = parents.get(node)
        while cur is not None:
            if cur in seen:
                return f"hierarchy topology contains a cycle involving '{cur}'"
            seen.add(cur)
            cur = parents.get(cur)
    return None


def validate_dimension_matrix(
    *,
    agents: Sequence[Mapping[str, Any]],
    topology: str,
    topology_config: Mapping[str, Any] | None,
    interaction: str,
    decision: str,
    decision_config: Mapping[str, Any] | None,
    control_policy: str | None,
    evaluators: Sequence[Mapping[str, Any]] | None,
    sparse_auto_ring: bool = False,
) -> tuple[dict[str, str], ...]:
    """Validate `(topology, interaction, decision, evaluators, policy)` coherence."""
    diags: list[dict[str, str]] = []
    agent_ids = {str(a["agent_id"]) for a in agents}
    topo_cfg = dict(topology_config or {})
    dec_cfg = dict(decision_config or {})
    has_evals = bool(_decision_evaluators(evaluators))

    if topology == "singleton" and len(agents) != 1:
        diags.append(
            _diag(
                "error",
                "singleton_agent_count",
                f"Singleton topology permits exactly 1 agent, got {len(agents)}.",
                "Set count to 1 or switch topology (e.g. mesh, blackboard, hierarchy).",
            )
        )
    if topology == "hybrid":
        subs = topo_cfg.get("subgraphs")
        if not isinstance(subs, (list, tuple)) or not subs:
            diags.append(
                _diag(
                    "error",
                    "hybrid_missing_subgraphs",
                    "Hybrid topology requires non-empty `topology_config.subgraphs`.",
                    "Declare `topology_config: {subgraphs: [...]}` in your config file or choose "
                    "another topology.",
                )
            )
    if topology == "hierarchy":
        raw_parents = topo_cfg.get("parents")
        if isinstance(raw_parents, Mapping) and raw_parents:
            err = _check_parents_valid({str(k): str(v) for k, v in raw_parents.items()}, agent_ids)
            if err is not None:
                diags.append(
                    _diag(
                        "error",
                        "hierarchy_invalid_tree",
                        err,
                        "Ensure every `parent` names a valid agent and forms an acyclic tree.",
                    )
                )
        elif len(agents) > 1:
            diags.append(
                _diag(
                    "error",
                    "hierarchy_missing_tree",
                    "Hierarchy topology with multiple agents needs parent->child edges.",
                    "Select an orchestrator (`--lead` / Lead dropdown) or specify `parents`.",
                )
            )
    if decision in _EVALUATOR_DECISIONS and not has_evals and control_policy is not None:
        diags.append(
            _diag(
                "error",
                "evaluator_required_for_decision",
                f"Decision protocol '{decision}' requires at least one configured independent "
                "evaluator, but none are configured.",
                "Add `evaluators:` to your config file, or switch decision to `delegated`, "
                "`majority`, or `agentic_subrun`.",
            )
        )
    if (
        topology == "isolated"
        and interaction not in _ISOLATED_SAFE_INTERACTIONS
        and control_policy is not None
    ):
        diags.append(
            _diag(
                "error",
                "isolated_incompatible_interaction",
                f"Topology 'isolated' blocks inter-agent communication required by interaction "
                f"'{interaction}'.",
                "Use `independent_exploration` or `competition` with `isolated`, or switch "
                "topology to `mesh`, `blackboard`, or `hierarchy`.",
            )
        )
    if interaction == "blackboard_collaboration" and topology in {"isolated", "singleton"}:
        diags.append(
            _diag(
                "error",
                "blackboard_collab_needs_shared_board",
                f"Interaction 'blackboard_collaboration' requires a shared blackboard, not "
                f"'{topology}'.",
                "Switch topology to `blackboard` or `mesh`.",
            )
        )

    # Actionable warnings for unusual-but-valid combinations
    if interaction == "delegation" and decision in _VOTE_DECISIONS:
        diags.append(
            _diag(
                "warning",
                "delegation_with_vote_decision",
                f"Delegation paired with vote decision '{decision}': rule_table will bridge "
                "via orchestrator synthesis -> blackboard peer review before voting.",
                "For faster hierarchical runs, consider `decision: delegated` "
                "(orchestrator decides).",
            )
        )
    elif (
        topology in {"hierarchy", "star"}
        and decision in _VOTE_DECISIONS
        and interaction != "delegation"
    ):
        diags.append(
            _diag(
                "warning",
                "restricted_topology_with_vote_decision",
                f"Topology '{topology}' restricts peer candidate visibility; voting under "
                f"'{decision}' relies on rule_table switching to `blackboard` + `peer_review`.",
                "Consider `decision: delegated` if you want the lead to decide without opening "
                "a full blackboard review.",
            )
        )
    if sparse_auto_ring:
        diags.append(
            _diag(
                "warning",
                "sparse_default_ring",
                "Sparse topology had no explicit `topology_config.edges`; generated a default "
                "directed ring connecting all agents.",
                "Declare `topology_config: {edges: [[a, b], ...]}` for a custom graph.",
            )
        )
    if decision == "weighted" and not dec_cfg.get("weights"):
        diags.append(
            _diag(
                "warning",
                "weighted_missing_weights",
                "Decision 'weighted' has no `decision_config.weights`; all voters default to 1.0.",
                "Specify `decision_config: {weights: {agent_id: 2.0, ...}}` in your config file.",
            )
        )
    if decision == "argument_based" and interaction not in {
        "deliberation",
        "adversarial_reasoning",
    }:
        diags.append(
            _diag(
                "warning",
                "argument_based_without_argumentation",
                f"Decision 'argument_based' scores blackboard `topic=argument` posts, which "
                f"interaction '{interaction}' does not normally instruct agents to write.",
                "Pair `argument_based` with `deliberation` or `adversarial_reasoning`, or switch "
                "decision to `delegated` / `majority`.",
            )
        )
    if decision == "none" and control_policy == "rule_table":
        diags.append(
            _diag(
                "warning",
                "none_decision_with_policy",
                "Decision 'none' preserves all candidates without selecting a single winner.",
                "The run will escalate/pause with all preserved candidates once review finishes.",
            )
        )
    return tuple(diags)


def resolve_start_config(
    *,
    file_config: Mapping[str, Any] | None = None,
    cli_agents: Sequence[str] = (),
    cli_agents_json: str | None = None,
    cli_count: int | None = None,
    cli_harness: str | None = None,
    cli_model: str | None = None,
    cli_effort: str | None = None,
    cli_topology: str | None = None,
    cli_topology_config: Mapping[str, Any] | None = None,
    cli_interaction: str | None = None,
    cli_decision: str | None = None,
    cli_control_policy: str | None = None,
    cli_lead: str | None = None,
    cli_permission_profile: str | None = None,
    cli_bypass_permissions: bool | None = None,
    cli_objective: str | None = None,
    cli_evaluators: Sequence[Mapping[str, Any]] | None = None,
    cli_checkpoint_triggers: Mapping[str, Any] | None = None,
    intake_mode: str = DEFAULT_INTAKE_MODE,
    rsi_advice: Mapping[str, Any] | None = None,
) -> StartConfig:
    """Resolve `swarmh start` parameters from defaults -> RSI advice -> config file -> CLI."""
    mode = str(intake_mode or DEFAULT_INTAKE_MODE).strip().lower()
    if mode not in VALID_INTAKE_MODES:
        raise RunConfigError(
            f"invalid intake_mode '{intake_mode}' (allowed: {', '.join(VALID_INTAKE_MODES)})"
        )
    cfg = dict(file_config or {})
    rsi_dims, rsi_source, candidate_adoptions = _extract_rsi_defaults(mode, rsi_advice)
    field_sources: dict[str, str] = {}

    raw_count = cli_count if cli_count is not None else cfg.get("count")
    count: int | None = None
    if raw_count is not None:
        if isinstance(raw_count, bool) or not isinstance(raw_count, int) or raw_count < 1:
            raise RunConfigError(f"'count' must be an integer >= 1, got {raw_count!r}")
        count = raw_count
    field_sources["count"] = "user" if raw_count is not None else "fallback"

    harness_explicit = bool(cli_harness or cfg.get("harness"))
    harness = str(cli_harness or cfg.get("harness") or DEFAULT_HARNESS).strip()
    field_sources["harness"] = "user" if harness_explicit else "fallback"
    explicit_model = (
        str(cli_model).strip()
        if cli_model is not None
        else (str(cfg["model"]).strip() if cfg.get("model") is not None else None)
    )
    field_sources["model"] = "user" if explicit_model else "fallback"
    model = explicit_model if explicit_model else default_model_for_harness(harness)
    effort = (
        str(cli_effort).strip()
        if cli_effort is not None
        else (str(cfg["effort"]).strip() if cfg.get("effort") is not None else None)
    )
    field_sources["effort"] = "user" if effort is not None else "fallback"

    perm_explicit = bool(cli_permission_profile or cfg.get("permission_profile"))
    permission_profile = str(
        cli_permission_profile or cfg.get("permission_profile") or DEFAULT_PERMISSION_PROFILE
    ).strip()
    field_sources["permission_profile"] = "user" if perm_explicit else "fallback"
    if permission_profile not in VALID_PERMISSION_PROFILES:
        raise RunConfigError(
            f"invalid permission_profile '{permission_profile}' "
            f"(allowed: {sorted(VALID_PERMISSION_PROFILES)})"
        )

    bypass = cfg.get("bypass_permissions", False)
    if cli_permission_profile is not None:
        bypass = False
    if cli_bypass_permissions is not None:
        bypass = cli_bypass_permissions
    if not isinstance(bypass, bool):
        raise RunConfigError("'bypass_permissions' must be a boolean")
    if bypass:
        permission_profile = "full_access"

    counts: dict[str, int] = {}
    agents: list[dict[str, Any]] = []

    if cli_agents and cli_agents_json:
        raise RunConfigError("use either --agent or --agents-json, not both")

    if cli_agents_json is not None:
        try:
            raw_list = json.loads(cli_agents_json)
        except json.JSONDecodeError as exc:
            raise RunConfigError(f"--agents-json must be valid JSON: {exc}") from exc
        if not isinstance(raw_list, list) or not raw_list:
            raise RunConfigError("--agents-json must be a non-empty JSON array of agent objects")
        for item in raw_list:
            if not isinstance(item, Mapping):
                raise RunConfigError("each --agents-json item must be an object")
            agents.append(
                _normalize_agent_dict(
                    item,
                    counts,
                    fallback_harness=harness,
                    fallback_model=explicit_model,
                    fallback_effort=effort,
                )
            )
    elif cli_agents:
        for spec in cli_agents:
            agents.append(parse_agent_spec(spec, counts))
        if cli_count is not None:
            if len(agents) == 1:
                agents = _replicate_agent(agents[0], cli_count)
            elif len(agents) != cli_count:
                raise RunConfigError(
                    f"--count {cli_count} conflicts with {len(agents)} explicit --agent specs"
                )
    elif cfg.get("agents") is not None:
        raw_cfg_agents = cfg["agents"]
        if not isinstance(raw_cfg_agents, list) or not raw_cfg_agents:
            raise RunConfigError("config 'agents' must be a non-empty list")
        for item in raw_cfg_agents:
            if isinstance(item, str):
                agents.append(parse_agent_spec(item, counts))
            elif isinstance(item, Mapping):
                agents.append(
                    _normalize_agent_dict(
                        item,
                        counts,
                        fallback_harness=harness,
                        fallback_model=explicit_model,
                        fallback_effort=effort,
                    )
                )
            else:
                raise RunConfigError(f"invalid agent entry in config: {item!r}")
        if cli_count is not None:
            if len(agents) == 1:
                agents = _replicate_agent(agents[0], cli_count)
            elif len(agents) != cli_count:
                raise RunConfigError(
                    f"--count {cli_count} conflicts with {len(agents)} agents in config"
                )
    else:
        effective_count = count if count is not None else DEFAULT_AGENT_COUNT
        for idx in range(1, effective_count + 1):
            entry: dict[str, Any] = {
                "agent_id": f"{harness}-{idx}",
                "harness": harness,
                "model": model,
            }
            if effort:
                entry["effort"] = effort
            agents.append(entry)

    seen_ids: set[str] = set()
    agent_parents: dict[str, str] = {}
    agent_stages: dict[int, list[str]] = {}
    for entry in agents:
        if bypass:
            entry.setdefault("options", {})["permission_profile"] = permission_profile
        aid = str(entry["agent_id"])
        if aid in seen_ids:
            raise RunConfigError(f"duplicate agent_id '{aid}'")
        seen_ids.add(aid)
        if "parent" in entry:
            agent_parents[aid] = str(entry.pop("parent"))
        if "stage" in entry:
            st_idx = int(entry.pop("stage"))
            agent_stages.setdefault(st_idx, []).append(aid)

    agent_ids = [str(a["agent_id"]) for a in agents]
    raw_lead = (
        cli_lead
        if cli_lead is not None
        else next(
            (
                cfg[k]
                for k in ("lead", "orchestrator", "root", "hub", "delegator")
                if cfg.get(k) is not None and str(cfg[k]).strip()
            ),
            None,
        )
    )
    explicit_lead = (
        str(raw_lead).strip() if raw_lead is not None and str(raw_lead).strip() else None
    )
    if explicit_lead is not None and explicit_lead not in seen_ids:
        raise RunConfigError(
            f"configured lead/orchestrator '{explicit_lead}' is not in agents {agent_ids}"
        )

    if cli_topology or cfg.get("topology"):
        topology = str(cli_topology or cfg.get("topology")).strip()
        field_sources["topology"] = "user"
    elif "topology" in rsi_dims and rsi_source is not None:
        topology = rsi_dims["topology"]
        field_sources["topology"] = rsi_source
    else:
        topology = "mesh"
        field_sources["topology"] = "fallback"
    topo_cfg: dict[str, Any] = {}
    if isinstance(cfg.get("topology_config"), Mapping):
        topo_cfg.update(dict(cfg["topology_config"]))
    if isinstance(cli_topology_config, Mapping):
        topo_cfg.update(dict(cli_topology_config))

    sparse_auto_ring = False
    resolved_lead: str | None = explicit_lead

    if topology == "star":
        hub = (
            explicit_lead
            or (str(topo_cfg["hub"]).strip() if topo_cfg.get("hub") else None)
            or next((str(a["agent_id"]) for a in agents if a.get("role") == "hub"), None)
            or (agent_ids[0] if agent_ids else None)
        )
        if hub is not None:
            topo_cfg["hub"] = hub
            resolved_lead = hub
            for a in agents:
                if a["agent_id"] == hub:
                    a["role"] = "hub"
                elif explicit_lead is not None and a.get("role") == "hub":
                    a.pop("role", None)
    elif topology == "hierarchy":
        raw_parents = topo_cfg.get("parents")
        parents: dict[str, str] = (
            {str(k): str(v) for k, v in raw_parents.items()}
            if isinstance(raw_parents, Mapping) and raw_parents
            else dict(agent_parents)
        )
        if explicit_lead is not None and parents:
            # If user explicitly picked a different orchestrator via `--lead`/UI, re-root to it
            # when it is not already the unique root of the existing parent map.
            existing_roots = [a for a in agent_ids if a not in parents]
            if existing_roots != [explicit_lead]:
                parents = {aid: explicit_lead for aid in agent_ids if aid != explicit_lead}
        if not parents and len(agent_ids) > 1:
            root = (
                explicit_lead
                or next(
                    (str(a["agent_id"]) for a in agents if str(a.get("role") or "") in _LEAD_ROLES),
                    None,
                )
                or agent_ids[0]
            )
            parents = {aid: root for aid in agent_ids if aid != root}
        if parents:
            topo_cfg["parents"] = parents
        roots = [aid for aid in agent_ids if aid not in parents]
        root_id = explicit_lead or (roots[0] if roots else (agent_ids[0] if agent_ids else None))
        if root_id is not None:
            resolved_lead = root_id
            for a in agents:
                if a["agent_id"] == root_id:
                    if str(a.get("role") or "") not in _LEAD_ROLES:
                        a["role"] = "lead"
                elif explicit_lead is not None and str(a.get("role") or "") in _LEAD_ROLES:
                    a.pop("role", None)
    elif topology == "linear":
        if "stages" not in topo_cfg:
            if agent_stages:
                topo_cfg["stages"] = [agent_stages[idx] for idx in sorted(agent_stages)]
            else:
                topo_cfg["stages"] = [[aid] for aid in agent_ids]
    elif topology == "sparse" and not topo_cfg.get("edges") and len(agent_ids) >= 2:
        topo_cfg["edges"] = [
            [agent_ids[i], agent_ids[(i + 1) % len(agent_ids)]] for i in range(len(agent_ids))
        ]
        sparse_auto_ring = True

    if resolved_lead is None:
        resolved_lead = next(
            (str(a["agent_id"]) for a in agents if str(a.get("role") or "") in _LEAD_ROLES),
            agent_ids[0] if agent_ids else None,
        )

    raw_evaluators = cli_evaluators if cli_evaluators is not None else cfg.get("evaluators")
    evaluators: tuple[dict[str, Any], ...] | None = None
    if raw_evaluators is not None:
        if not isinstance(raw_evaluators, (list, tuple)):
            raise RunConfigError("config 'evaluators' must be a list of objects")
        parsed_evals: list[dict[str, Any]] = []
        for item in raw_evaluators:
            if not isinstance(item, Mapping):
                raise RunConfigError("each entry in config 'evaluators' must be an object")
            parsed_evals.append(dict(item))
        evaluators = tuple(parsed_evals)

    decision_evals = _decision_evaluators(evaluators)
    if cli_interaction or cfg.get("interaction"):
        interaction = str(cli_interaction or cfg.get("interaction")).strip()
        field_sources["interaction"] = "user"
    elif "interaction" in rsi_dims and rsi_source is not None:
        interaction = rsi_dims["interaction"]
        field_sources["interaction"] = rsi_source
    else:
        interaction = DEFAULT_INTERACTION
        field_sources["interaction"] = "fallback"

    default_decision = (
        DEFAULT_EVALUATED_DECISION
        if decision_evals
        else ("delegated" if interaction == "delegation" else DEFAULT_DECISION)
    )
    if cli_decision or cfg.get("decision"):
        raw_decision = str(cli_decision or cfg.get("decision")).strip()
        decision = _DECISION_ALIASES.get(raw_decision, raw_decision)
        field_sources["decision"] = "user"
    elif "decision" in rsi_dims and rsi_source is not None:
        # Don't adopt an evaluator-requiring decision (e.g. truth_wins) when no decision
        # evaluator is configured on this run.
        cand_dec = rsi_dims["decision"]
        if cand_dec in _EVALUATOR_DECISIONS and not decision_evals:
            decision = default_decision
            field_sources["decision"] = "fallback"
        else:
            decision = cand_dec
            field_sources["decision"] = rsi_source
    else:
        decision = default_decision
        field_sources["decision"] = "fallback"
    objective_raw = cli_objective if cli_objective is not None else cfg.get("objective")
    objective = str(objective_raw).strip() if objective_raw is not None else None

    if cli_control_policy is not None:
        raw_policy = str(cli_control_policy).strip()
        control_policy: str | None = (
            None if raw_policy.lower() in _MANUAL_POLICY_SENTINELS else raw_policy
        )
        field_sources["control_policy"] = "user"
    elif "control_policy" in cfg:
        cfg_policy = cfg["control_policy"]
        if cfg_policy is None:
            control_policy = None
        else:
            raw_policy = str(cfg_policy).strip()
            control_policy = None if raw_policy.lower() in _MANUAL_POLICY_SENTINELS else raw_policy
        field_sources["control_policy"] = "user"
    else:
        control_policy = DEFAULT_CONTROL_POLICY
        field_sources["control_policy"] = "fallback"

    adopted_any_rsi = any(
        field_sources.get(dim) == "rsi:default" for dim in ("topology", "interaction", "decision")
    )
    resolved_adoptions = tuple(candidate_adoptions) if adopted_any_rsi else ()

    if isinstance(cfg.get("control_policy_config"), Mapping):
        control_policy_config: Mapping[str, Any] | None = dict(cfg["control_policy_config"])
    elif control_policy == "rule_table":
        if (
            decision_evals
            and interaction in {"independent_exploration", "deliberation", "peer_review"}
            and decision != "none"
        ):
            control_policy_config = None
        else:
            control_policy_config = {
                "rules": _default_rules_for(
                    topology=topology,
                    interaction=interaction,
                    decision=decision,
                    has_evaluators=bool(decision_evals),
                    lead=resolved_lead,
                )
            }
    else:
        control_policy_config = None

    if cli_checkpoint_triggers is not None and control_policy == "rule_table":
        merged_policy_cfg = dict(control_policy_config) if control_policy_config is not None else {}
        merged_policy_cfg["checkpoint_triggers"] = dict(cli_checkpoint_triggers)
        control_policy_config = merged_policy_cfg

    interaction_config = (
        dict(cfg["interaction_config"])
        if isinstance(cfg.get("interaction_config"), Mapping)
        else None
    )
    if interaction == "independent_exploration":
        if interaction_config is None:
            interaction_config = {"require_hypothesis": False}
        elif "require_hypothesis" not in interaction_config:
            interaction_config["require_hypothesis"] = False
    elif interaction == "delegation" and resolved_lead is not None:
        if interaction_config is None:
            interaction_config = {"delegator": resolved_lead}
        elif not interaction_config.get("delegator") or explicit_lead is not None:
            interaction_config["delegator"] = resolved_lead
    elif interaction == "competition" and not decision_evals:
        if interaction_config is None:
            interaction_config = {"require_tree": False}
        elif "require_tree" not in interaction_config:
            interaction_config["require_tree"] = False

    decision_config = (
        dict(cfg["decision_config"]) if isinstance(cfg.get("decision_config"), Mapping) else None
    )
    if decision == "delegated" and resolved_lead is not None:
        if decision_config is None:
            decision_config = {"delegate": resolved_lead}
        elif not decision_config.get("delegate") or explicit_lead is not None:
            decision_config["delegate"] = resolved_lead
        if interaction == "delegation" and "accept_delegate_authored" not in decision_config:
            decision_config["accept_delegate_authored"] = True
    elif decision == "agentic_subrun" and decision_config is None:
        decision_config = {"spawn_judges": True, "budget_slice": {"max_turns": 12}}

    topology_config: Mapping[str, Any] | None = topo_cfg if topo_cfg else None
    diagnostics = validate_dimension_matrix(
        agents=agents,
        topology=topology,
        topology_config=topology_config,
        interaction=interaction,
        decision=decision,
        decision_config=decision_config,
        control_policy=control_policy,
        evaluators=evaluators,
        sparse_auto_ring=sparse_auto_ring,
    )

    raw_tools = cfg.get("tools")
    tools: dict[str, Any] | None = None
    if raw_tools is not None:
        if not isinstance(raw_tools, Mapping):
            raise RunConfigError("'tools' in run config must be a mapping of pack specs")
        tools = {str(k): v for k, v in raw_tools.items()}

    return StartConfig(
        agents=tuple(agents),
        topology=topology,
        interaction=interaction,
        decision=decision,
        permission_profile=permission_profile,
        bypass_permissions=bypass,
        objective=objective,
        control_policy=control_policy,
        control_policy_config=control_policy_config,
        evaluators=evaluators,
        topology_config=topology_config,
        interaction_config=interaction_config,
        decision_config=decision_config,
        tools=tools,
        lead=resolved_lead,
        diagnostics=diagnostics,
        intake_mode=mode,
        rsi_adoptions=resolved_adoptions,
        field_sources=field_sources,
    )


# ---------------------------------------------------------------------------
# Launch plan: the primitives' parameters a client submits to start a run
# ---------------------------------------------------------------------------


_TIER_A_HARNESSES: frozenset[str] = frozenset({"codex", "claude", "agy", "opencode"})
_TIER_B_HARNESSES: frozenset[str] = frozenset({"pi"})
_AIM_PLUMBING_RE = re.compile(
    r"(?:\bswarmh?\s+(?:snapshot|blackboard|hypothesis|candidate|message|run)\b|"
    r"--run\s+\S+|"
    r"\b(?:candidate\.(?:publish|approve|object)|hypothesis\.add|blackboard\.post|message\.send)\b)"
)


def lint_aim(statement: str) -> tuple[str, ...]:
    """Warn (never rewrite) when the user's objective mentions swarmh plumbing (BACKLOG-1 §C)."""
    if not statement:
        return ()
    if _AIM_PLUMBING_RE.search(statement):
        return (
            "the aim mentions swarmh plumbing; agents receive MCP tools + swarmh_brief instead "
            "(leaving the aim text untouched)",
        )
    return ()


def surface_tier_for_harness(harness: str) -> str:
    """Return the nominal surface tier ('tier_a' | 'tier_b' | 'tier_c') for `harness`."""
    if harness in _TIER_A_HARNESSES:
        return "tier_a"
    if harness in _TIER_B_HARNESSES:
        return "tier_b"
    return "tier_c"


def agent_system_prompt(
    run_id: str,
    agent_id: str,
    peer_ids: Sequence[str],
    working_dir: str | None,
    *,
    surface_tier: str = "tier_c",
    topology: str = "mesh",
    role: str | None = None,
    parent: str | None = None,
    children: Sequence[str] = (),
    hub: str | None = None,
    stage_desc: str | None = None,
) -> str:
    peers = ", ".join(p for p in peer_ids if p != agent_id) or "(none)"
    if surface_tier in {"tier_a", "tier_b"}:
        cwd_part = f" Cwd: {working_dir}." if working_dir else ""
        if topology == "hierarchy":
            if parent is None and children:
                rel = f"Role: orchestrator (root). Direct reports: {', '.join(children)}."
            elif parent is not None and children:
                rel = f"Role: sub-lead. Manager: {parent}. Direct reports: {', '.join(children)}."
            elif parent is not None:
                rel = f"Role: worker. Manager (parent): {parent}."
            else:
                rel = f"Role: {role or 'participant'}."
            return f"You are swarmh participant '{agent_id}' in run '{run_id}'. {rel}{cwd_part}"
        if topology == "star":
            if hub == agent_id:
                spokes = ", ".join(p for p in peer_ids if p != agent_id) or "(none)"
                rel = f"Role: hub. Spokes: {spokes}."
            elif hub:
                rel = f"Role: spoke. Hub: {hub}."
            else:
                rel = f"Peers: {peers}."
            return f"You are swarmh participant '{agent_id}' in run '{run_id}'. {rel}{cwd_part}"
        if topology == "linear" and stage_desc:
            return (
                f"You are swarmh participant '{agent_id}' in run '{run_id}'. {stage_desc}{cwd_part}"
            )
        if topology in {"isolated", "singleton"}:
            return (
                f"You are swarmh participant '{agent_id}' in run '{run_id}'. "
                f"Topology: {topology} (working independently).{cwd_part}"
            )
        return (
            f"You are swarmh participant '{agent_id}' in run '{run_id}'. Peers: {peers}.{cwd_part}"
        )
    cwd_line = f"Working directory: {working_dir}\n" if working_dir else ""
    return (
        f"You are swarmh participant '{agent_id}' in run '{run_id}'.\n"
        f"{cwd_line}"
        f"Peers in this run: {peers}\n"
        "Your environment already provides SWARMH_STATE_DIR, SWARMH_AUTH_FILE, SWARMH_RUN_ID, and "
        "SWARMH_AGENT_ID, so `swarmh` CLI commands automatically authenticate as your agent.\n"
        "IMPORTANT: Always execute `swarmh ...` commands using your shell/bash tool — never just "
        "print a `swarmh` or `candidate.*` command as plain chat text.\n"
        "Use `swarmh` (via bash) to share progress, publish results, and review peers:\n"
        f"  swarmh snapshot {run_id}\n"
        f'  swarmh blackboard.post --run {run_id} --topic progress --body "..."\n'
        f"  swarmh hypothesis.add --run {run_id} --hypothesis-id hyp-{agent_id}-1 "
        '--statement "..."\n'
        f"  swarmh candidate.publish --run {run_id} --candidate-id cand-{agent_id}-1 "
        '--summary "..."\n'
        f"  swarmh candidate.approve --run {run_id} --candidate-id <ID> --revision <REV>\n"
        f"  swarmh candidate.object --run {run_id} --candidate-id <ID> --revision <REV> "
        '--reason "..."\n'
        f'  swarmh message.send --run {run_id} --to broadcast --body "..."\n'
        "COMMUNICATION & TURN RULE: Announce published/revised candidates to peers via "
        "`message.send --to broadcast` (or `blackboard.post`). Do NOT poll `swarmh snapshot` in a "
        "long loop — end your turn after acting so incoming `<swarmh-message>` messages and phase "
        "directives are delivered while you are idle.\n"
    )


def agent_task_prompt(
    run_id: str,
    agent_id: str,
    statement: str,
    *,
    surface_tier: str = "tier_c",
) -> str:
    if surface_tier in {"tier_a", "tier_b"}:
        return statement
    return (
        f"Swarmh run {run_id} (agent {agent_id}). Objective:\n\n"
        f"{statement}\n\n"
        "Start working on the objective now. When you form a concrete approach or result, "
        "execute via your shell/bash tool (do not just print as text): "
        f"`swarmh hypothesis.add --run {run_id} ...` / "
        f"`swarmh candidate.publish --run {run_id} ...` "
        f"(or `swarmh blackboard.post --run {run_id} ...`), then end your turn so peer updates "
        "arrive."
    )


def _stage_description(
    agent_id: str,
    stages: Sequence[Sequence[str]],
) -> str | None:
    total = len(stages)
    for idx, group in enumerate(stages):
        if agent_id in group:
            parts = [f"Linear stage {idx + 1} of {total}."]
            if idx > 0:
                parts.append(f"Receives from: {', '.join(stages[idx - 1])}.")
            if idx + 1 < total:
                parts.append(f"Hands off to: {', '.join(stages[idx + 1])}.")
            return " ".join(parts)
    return None


def config_propose_params(
    resolved: StartConfig,
    *,
    run_id: str,
    statement: str,
    working_dir: str | None,
) -> dict[str, Any]:
    """The `config.propose` parameters for a resolved start config (prompts and cwd filled in)."""
    agents = [dict(a) for a in resolved.agents]
    peer_ids = [str(a["agent_id"]) for a in agents]
    topo_cfg = dict(resolved.topology_config or {})
    raw_parents = topo_cfg.get("parents")
    parents_map = (
        {str(k): str(v) for k, v in raw_parents.items()} if isinstance(raw_parents, Mapping) else {}
    )
    hub_id = str(topo_cfg["hub"]) if topo_cfg.get("hub") is not None else None
    raw_stages = topo_cfg.get("stages")
    stages_list = (
        [[str(x) for x in st] for st in raw_stages] if isinstance(raw_stages, (list, tuple)) else []
    )
    for spec in agents:
        aid = str(spec["agent_id"])
        existing_opts = dict(spec["options"]) if isinstance(spec.get("options"), dict) else {}
        tier = surface_tier_for_harness(str(spec.get("harness", "")))
        children = sorted(c for c, p in parents_map.items() if p == aid)
        stage_desc = _stage_description(aid, stages_list) if stages_list else None
        opts: dict[str, Any] = {
            "permission_profile": resolved.permission_profile,
            "system_prompt": agent_system_prompt(
                run_id,
                aid,
                peer_ids,
                working_dir,
                surface_tier=tier,
                topology=resolved.topology,
                role=str(spec["role"]) if spec.get("role") is not None else None,
                parent=parents_map.get(aid),
                children=children,
                hub=hub_id,
                stage_desc=stage_desc,
            ),
            "task_prompt": agent_task_prompt(run_id, aid, statement, surface_tier=tier),
        }
        if working_dir:
            opts["cwd"] = str(working_dir)
        if resolved.tools:
            opts["tools"] = dict(resolved.tools)
        opts.update(existing_opts)
        spec["options"] = opts

    params: dict[str, Any] = {
        "topology": resolved.topology,
        "interaction": resolved.interaction,
        "decision": resolved.decision,
        "agents": agents,
    }
    if resolved.control_policy is not None:
        params["control_policy"] = resolved.control_policy
    if resolved.control_policy_config is not None:
        params["control_policy_config"] = dict(resolved.control_policy_config)
    if resolved.evaluators is not None:
        params["evaluators"] = [dict(e) for e in resolved.evaluators]
    if resolved.topology_config is not None:
        params["topology_config"] = dict(resolved.topology_config)
    if resolved.interaction_config is not None:
        params["interaction_config"] = dict(resolved.interaction_config)
    if resolved.decision_config is not None:
        params["decision_config"] = dict(resolved.decision_config)
    if resolved.rsi_adoptions:
        params["rsi_adoptions"] = [dict(a) for a in resolved.rsi_adoptions]
    return params


_OVERRIDE_KEYS: frozenset[str] = frozenset(
    {
        "count",
        "harness",
        "model",
        "effort",
        "agents",
        "topology",
        "topology_config",
        "interaction",
        "decision",
        "control_policy",
        "lead",
        "permission_profile",
        "bypass_permissions",
        "objective",
        "evaluators",
        "checkpoint_triggers",
    }
)


def _text(value: Any) -> str | None:
    """A non-empty stripped string, or None (an empty form field means "not given")."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def plan_start(
    *,
    run_id: str,
    aim: str = "",
    working_dir: str | None = None,
    config_text: str | None = None,
    overrides: Mapping[str, Any] | None = None,
    intake_mode: str = DEFAULT_INTAKE_MODE,
    rsi_advice: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve a launch exactly as `swarmh start` does: defaults -> config document -> overrides.

    `config_text` is the content of a `swarm.yaml` / `swarm.json`; `overrides` carries the same
    names as the `swarmh start` flags (`count`, `harness`, `model`, `effort`, `agents`,
    `topology`, `interaction`, `decision`, `control_policy`, `permission_profile`,
    `bypass_permissions`, `objective`). The caller submits `objective.propose`
    with `statement` and `config.propose` with `config`, then approves both.
    """
    over = dict(overrides or {})
    unknown = sorted(set(over) - _OVERRIDE_KEYS)
    if unknown:
        raise RunConfigError(f"unknown override(s): {', '.join(unknown)}")
    file_cfg = parse_config_text(config_text) if config_text and config_text.strip() else None

    raw_agents = over.get("agents")
    spec_agents: list[str] = []
    agents_json: str | None = None
    if raw_agents:
        if not isinstance(raw_agents, list):
            raise RunConfigError("'agents' must be a list of agent specs or objects")
        if all(isinstance(a, str) for a in raw_agents):
            spec_agents = [str(a) for a in raw_agents]
        else:
            agents_json = json.dumps(raw_agents)
    count = over.get("count")
    if isinstance(count, str):
        count = int(count) if count.strip() else None

    raw_topo_cfg = over.get("topology_config")
    topo_cfg_override = dict(raw_topo_cfg) if isinstance(raw_topo_cfg, Mapping) else None
    raw_evals_override = over.get("evaluators")
    evals_override: list[Mapping[str, Any]] | None = None
    if raw_evals_override is not None:
        if not isinstance(raw_evals_override, list) or not all(
            isinstance(item, Mapping) for item in raw_evals_override
        ):
            raise RunConfigError("'evaluators' override must be a list of objects")
        evals_override = [dict(item) for item in raw_evals_override]
    raw_cp_triggers = over.get("checkpoint_triggers")
    cp_triggers_override: dict[str, Any] | None = None
    if raw_cp_triggers is not None:
        if not isinstance(raw_cp_triggers, Mapping):
            raise RunConfigError("'checkpoint_triggers' override must be an object")
        cp_triggers_override = dict(raw_cp_triggers)
    resolved = resolve_start_config(
        file_config=file_cfg,
        cli_agents=spec_agents,
        cli_agents_json=agents_json,
        cli_count=count,
        cli_harness=_text(over.get("harness")),
        cli_model=_text(over.get("model")),
        cli_effort=_text(over.get("effort")),
        cli_topology=_text(over.get("topology")),
        cli_topology_config=topo_cfg_override,
        cli_interaction=_text(over.get("interaction")),
        cli_decision=_text(over.get("decision")),
        cli_control_policy=_text(over.get("control_policy")),
        cli_lead=_text(over.get("lead")),
        cli_permission_profile=_text(over.get("permission_profile")),
        cli_bypass_permissions=over.get("bypass_permissions"),
        cli_objective=_text(over.get("objective")),
        cli_evaluators=evals_override,
        cli_checkpoint_triggers=cp_triggers_override,
        intake_mode=intake_mode,
        rsi_advice=rsi_advice,
    )
    statement = str(resolved.objective or aim or "").strip()
    cwd = _text(working_dir)
    aim_warnings = list(lint_aim(statement))
    diagnostics = [dict(d) for d in resolved.diagnostics]
    for msg in aim_warnings:
        diagnostics.append(_diag("warning", "aim_contains_plumbing", msg))
    warnings = [
        *aim_warnings,
        *(d["message"] for d in resolved.diagnostics if d["severity"] == "warning"),
    ]
    return {
        "run_id": run_id,
        "statement": statement,
        "working_dir": cwd,
        "lead": resolved.lead,
        "bypass_permissions": resolved.bypass_permissions,
        "permission_profile": resolved.permission_profile,
        "intake_mode": resolved.intake_mode,
        "field_sources": dict(resolved.field_sources),
        "rsi_adoptions": [dict(a) for a in resolved.rsi_adoptions],
        "rsi_advice": dict(rsi_advice) if isinstance(rsi_advice, Mapping) else None,
        "warnings": warnings,
        "diagnostics": diagnostics,
        "config": config_propose_params(
            resolved, run_id=run_id, statement=statement, working_dir=cwd
        ),
    }


__all__ = [
    "DEFAULT_AGENT_COUNT",
    "DEFAULT_CONTROL_POLICY",
    "DEFAULT_DECISION",
    "DEFAULT_EVALUATED_DECISION",
    "DEFAULT_HARNESS",
    "DEFAULT_INTAKE_MODE",
    "DEFAULT_INTERACTION",
    "DEFAULT_OPENCODE_MODEL",
    "DEFAULT_PERMISSION_PROFILE",
    "VALID_INTAKE_MODES",
    "VALID_PERMISSION_PROFILES",
    "RunConfigError",
    "StartConfig",
    "agent_system_prompt",
    "agent_task_prompt",
    "config_propose_params",
    "default_model_for_harness",
    "lint_aim",
    "load_config_file",
    "parse_agent_spec",
    "parse_config_text",
    "plan_start",
    "resolve_start_config",
    "surface_tier_for_harness",
    "validate_dimension_matrix",
]
