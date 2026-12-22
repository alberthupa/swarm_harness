"""AUTO-GENERATED from primitives.yaml by scripts/generate_primitive_types.py.

Do not edit manually; run `task primitives:gen` after updating primitives.yaml.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Any, NotRequired, Required, TypedDict

PRIMITIVE_REGISTRY_VERSION = 1


class PrimitiveName(StrEnum):
    """Canonical primitive identifiers generated from primitives.yaml."""

    RUN_CREATE = "run.create"
    RUN_PAUSE = "run.pause"
    RUN_RESUME = "run.resume"
    RUN_TERMINATE = "run.terminate"
    RUN_FORK = "run.fork"
    RUN_STATUS = "run.status"
    OBJECTIVE_PROPOSE = "objective.propose"
    OBJECTIVE_AMEND = "objective.amend"
    OBJECTIVE_APPROVE = "objective.approve"
    OBJECTIVE_SHOW = "objective.show"
    CONFIG_PROPOSE = "config.propose"
    CONFIG_AMEND = "config.amend"
    CONFIG_APPROVE = "config.approve"
    CONFIG_SHOW = "config.show"
    AGENT_SPAWN = "agent.spawn"
    AGENT_KILL = "agent.kill"
    AGENT_RESTART = "agent.restart"
    AGENTS_EXPAND = "agents.expand"
    AGENTS_REDUCE = "agents.reduce"
    AGENT_SEND = "agent.send"
    PAIRING_REPLACE = "pairing.replace"
    HEALTH_CHECK = "health.check"
    HEALTH_STATUS = "health.status"
    HEALTH_PROBE = "health.probe"
    AGENT_NUDGE = "agent.nudge"
    TOPOLOGY_RECONFIGURE = "topology.reconfigure"
    TOPOLOGY_SHOW = "topology.show"
    INTERACTION_SWITCH = "interaction.switch"
    INTERACTION_SHOW = "interaction.show"
    DECISION_SWITCH = "decision.switch"
    DECISION_REQUEST = "decision.request"
    DECISION_RESULT = "decision.result"
    EVALUATION_REQUEST = "evaluation.request"
    EVALUATION_CHECKPOINT = "evaluation.checkpoint"
    EVALUATION_SHOW = "evaluation.show"
    EVALUATION_CONFIGURE = "evaluation.configure"
    MESSAGE_SEND = "message.send"
    BLACKBOARD_POST = "blackboard.post"
    BLACKBOARD_READ = "blackboard.read"
    BLACKBOARD_CLAIM = "blackboard.claim"
    CANDIDATE_PUBLISH = "candidate.publish"
    CANDIDATE_APPROVE = "candidate.approve"
    CANDIDATE_OBJECT = "candidate.object"
    HYPOTHESIS_ADD = "hypothesis.add"
    HYPOTHESIS_DISMISS = "hypothesis.dismiss"
    HYPOTHESIS_REOPEN = "hypothesis.reopen"
    WORKSPACE_INIT = "workspace.init"
    WORKSPACE_BUNDLE = "workspace.bundle"
    WORKSPACE_ISOLATE = "workspace.isolate"
    WORKSPACE_SHARE = "workspace.share"
    WORKSPACE_MERGE = "workspace.merge"
    WORKSPACE_PROMOTE = "workspace.promote"
    TREE_CREATE = "tree.create"
    TREE_CHECKOUT = "tree.checkout"
    TREE_BRANCH = "tree.branch"
    TREE_COMMIT = "tree.commit"
    TREE_MERGE = "tree.merge"
    TREE_DIFF = "tree.diff"
    TREE_PROMOTE = "tree.promote"
    TREE_LIST = "tree.list"
    ESCALATE = "escalate"
    APPROVAL_GRANT = "approval.grant"
    APPROVAL_DENY = "approval.deny"
    APPROVAL_CONFIGURE = "approval.configure"
    LOCK_SET = "lock.set"
    LOCK_CLEAR = "lock.clear"
    BUDGET_SET = "budget.set"
    BUDGET_SHOW = "budget.show"
    OBSERVE_SESSION = "observe_session"
    AGENT_HEARTBEAT = "agent.heartbeat"
    AGENT_HEALTH_CHANGED = "agent.health.changed"
    AGENT_USAGE = "agent.usage"
    HEALTH_CHECKED = "health.checked"
    RUN_RECOVERED = "run.recovered"
    RUN_ABANDON = "run.abandon"
    LIMIT_DETECTED = "limit.detected"
    TREE_RECORDED = "tree.recorded"
    EVALUATION_COMPLETED = "evaluation.completed"
    SUBRUN_REPORT = "subrun.report"
    APPROVAL_EXPIRE = "approval.expire"
    DEADLINE_REACHED = "deadline.reached"


class RunCreateParams(TypedDict, total=False):
    aim: Required[str]
    approval_mode: NotRequired[str]
    working_dir: NotRequired[str]
    budget: NotRequired[dict[str, Any]]
    metadata: NotRequired[dict[str, Any]]


class RunPauseParams(TypedDict, total=False):
    reason: NotRequired[str]


class RunResumeParams(TypedDict, total=False):
    reason: NotRequired[str]


class RunTerminateParams(TypedDict, total=False):
    outcome: Required[str]
    reason: NotRequired[str]
    selected_candidate_id: NotRequired[str]


class RunForkParams(TypedDict, total=False):
    at_seq: NotRequired[int]
    purpose: NotRequired[str]
    config_overrides: NotRequired[dict[str, Any]]
    budget_slice: NotRequired[dict[str, Any]]
    child_run_id: NotRequired[str]
    apply: NotRequired[list[dict[str, Any]]]
    candidate_ids: NotRequired[list[str]]


class RunStatusParams(TypedDict, total=False):
    include_agents: NotRequired[bool]


class ObjectiveProposeParams(TypedDict, total=False):
    statement: Required[str]
    constraints: NotRequired[list[str]]
    success_criteria: NotRequired[list[str]]
    termination_conditions: NotRequired[list[str]]


class ObjectiveAmendParams(TypedDict, total=False):
    statement: NotRequired[str]
    constraints: NotRequired[list[str]]
    success_criteria: NotRequired[list[str]]
    termination_conditions: NotRequired[list[str]]


class ObjectiveApproveParams(TypedDict, total=False):
    revision: Required[int]


class ObjectiveShowParams(TypedDict, total=False):
    revision: NotRequired[int]


class ConfigProposeParams(TypedDict, total=False):
    topology: Required[str]
    interaction: Required[str]
    decision: Required[str]
    agents: Required[list[dict[str, Any]]]
    control_policy: NotRequired[str]
    evaluators: NotRequired[list[dict[str, Any]]]
    topology_config: NotRequired[dict[str, Any]]
    interaction_config: NotRequired[dict[str, Any]]
    decision_config: NotRequired[dict[str, Any]]
    control_policy_config: NotRequired[dict[str, Any]]
    rsi_adoptions: NotRequired[list[dict[str, Any]]]


class ConfigAmendParams(TypedDict, total=False):
    changes: Required[dict[str, Any]]


class ConfigApproveParams(TypedDict, total=False):
    revision: Required[int]


class ConfigShowParams(TypedDict, total=False):
    revision: NotRequired[int]


class AgentSpawnParams(TypedDict, total=False):
    agent_id: Required[str]
    harness: Required[str]
    model: Required[str]
    role: NotRequired[str]
    effort: NotRequired[str]
    options: NotRequired[dict[str, Any]]


class AgentKillParams(TypedDict, total=False):
    agent_id: Required[str]
    reason: NotRequired[str]


class AgentRestartParams(TypedDict, total=False):
    agent_id: Required[str]
    reason: NotRequired[str]
    delay_seconds: NotRequired[int | float]
    continuation: NotRequired[str]


class AgentsExpandParams(TypedDict, total=False):
    agents: Required[list[dict[str, Any]]]
    reason: NotRequired[str]


class AgentsReduceParams(TypedDict, total=False):
    agent_ids: Required[list[str]]
    reason: NotRequired[str]


class AgentSendParams(TypedDict, total=False):
    agent_id: Required[str]
    text: Required[str]


class PairingReplaceParams(TypedDict, total=False):
    agent_id: Required[str]
    harness: Required[str]
    model: Required[str]
    reason: NotRequired[str]
    options: NotRequired[dict[str, Any]]
    effort: NotRequired[str]
    continuation: NotRequired[str]


class HealthCheckParams(TypedDict, total=False):
    harness: Required[str]
    model: Required[str]
    working_dir: NotRequired[str]
    probe_timeout_seconds: NotRequired[int]
    effort: NotRequired[str]
    options: NotRequired[dict[str, Any]]
    agent_id: NotRequired[str]


class HealthStatusParams(TypedDict, total=False):
    agent_id: NotRequired[str]


class HealthProbeParams(TypedDict, total=False):
    agent_id: Required[str]
    timeout_seconds: NotRequired[int]


class AgentNudgeParams(TypedDict, total=False):
    agent_id: Required[str]
    prompt: NotRequired[str]
    interrupt: NotRequired[bool]


class TopologyReconfigureParams(TypedDict, total=False):
    graph: Required[str]
    edges: NotRequired[list[dict[str, Any]]]
    roles: NotRequired[dict[str, Any]]
    hub: NotRequired[str]
    parents: NotRequired[dict[str, Any]]
    stages: NotRequired[list[Any]]
    subgraphs: NotRequired[list[dict[str, Any]]]
    blackboard_slices: NotRequired[dict[str, Any]]
    allow_peer_candidate_read: NotRequired[bool]


class TopologyShowParams(TypedDict, total=False):
    pass


class InteractionSwitchParams(TypedDict, total=False):
    protocol: Required[str]
    preserve_competing: NotRequired[bool]
    config: NotRequired[dict[str, Any]]


class InteractionShowParams(TypedDict, total=False):
    pass


class DecisionSwitchParams(TypedDict, total=False):
    protocol: Required[str]
    config: NotRequired[dict[str, Any]]


class DecisionRequestParams(TypedDict, total=False):
    candidate_ids: NotRequired[list[str]]
    reason: NotRequired[str]


class DecisionResultParams(TypedDict, total=False):
    rationale: Required[str]
    selected_candidate_id: NotRequired[str]
    preserved_candidate_ids: NotRequired[list[str]]


class EvaluationRequestParams(TypedDict, total=False):
    category: Required[str]
    candidate_ids: NotRequired[list[str]]
    evaluator_id: NotRequired[str]
    criteria_revision: NotRequired[int]


class EvaluationCheckpointParams(TypedDict, total=False):
    candidate_ids: NotRequired[list[str]]
    tree_id: NotRequired[str]
    evaluator_id: NotRequired[str]
    criteria_revision: NotRequired[int]


class EvaluationShowParams(TypedDict, total=False):
    eval_id: NotRequired[str]
    checkpoints: NotRequired[bool]


class EvaluationConfigureParams(TypedDict, total=False):
    evaluators: Required[list[dict[str, Any]]]


class MessageSendParams(TypedDict, total=False):
    to: Required[str]
    body: Required[str]
    channel: NotRequired[str]


class BlackboardPostParams(TypedDict, total=False):
    topic: Required[str]
    body: Required[str]
    tags: NotRequired[list[str]]


class BlackboardReadParams(TypedDict, total=False):
    topic: NotRequired[str]
    since_seq: NotRequired[int]
    limit: NotRequired[int]


class BlackboardClaimParams(TypedDict, total=False):
    item_id: Required[str]
    note: NotRequired[str]


class CandidatePublishParams(TypedDict, total=False):
    candidate_id: Required[str]
    summary: Required[str]
    artifact_ref: NotRequired[str]
    tree_commit: NotRequired[str]
    tree_id: NotRequired[str]
    revision: NotRequired[int]
    parent_candidate_ids: NotRequired[list[str]]


class CandidateApproveParams(TypedDict, total=False):
    candidate_id: Required[str]
    revision: Required[int]
    note: NotRequired[str]


class CandidateObjectParams(TypedDict, total=False):
    candidate_id: Required[str]
    revision: Required[int]
    reason: Required[str]


class HypothesisAddParams(TypedDict, total=False):
    hypothesis_id: Required[str]
    statement: Required[str]
    evidence: NotRequired[list[str]]


class HypothesisDismissParams(TypedDict, total=False):
    hypothesis_id: Required[str]
    reason: Required[str]


class HypothesisReopenParams(TypedDict, total=False):
    hypothesis_id: Required[str]
    reason: Required[str]


class WorkspaceInitParams(TypedDict, total=False):
    source: Required[str]
    base_ref: NotRequired[str]


class WorkspaceBundleParams(TypedDict, total=False):
    reason: NotRequired[str]


class WorkspaceIsolateParams(TypedDict, total=False):
    agent_id: Required[str]
    base_ref: NotRequired[str]


class WorkspaceShareParams(TypedDict, total=False):
    agent_ids: Required[list[str]]
    workspace_id: Required[str]


class WorkspaceMergeParams(TypedDict, total=False):
    source: Required[str]
    target: Required[str]
    strategy: NotRequired[str]


class WorkspacePromoteParams(TypedDict, total=False):
    source: Required[str]
    target_ref: Required[str]


class TreeCreateParams(TypedDict, total=False):
    name: Required[str]
    base_ref: Required[str]
    owner_agent_id: NotRequired[str]
    kind: NotRequired[str]


class TreeCheckoutParams(TypedDict, total=False):
    tree_id: Required[str]
    ref: Required[str]


class TreeBranchParams(TypedDict, total=False):
    source_tree: Required[str]
    new_name: Required[str]
    owner_agent_id: NotRequired[str]
    kind: NotRequired[str]


class TreeCommitParams(TypedDict, total=False):
    tree_id: Required[str]
    message: NotRequired[str]


class TreeMergeParams(TypedDict, total=False):
    target_tree: Required[str]
    source_ref: Required[str]


class TreeDiffParams(TypedDict, total=False):
    base_ref: Required[str]
    head_ref: Required[str]


class TreePromoteParams(TypedDict, total=False):
    tree_id: Required[str]
    target_ref: Required[str]


class TreeListParams(TypedDict, total=False):
    owner_agent_id: NotRequired[str]


class EscalateParams(TypedDict, total=False):
    reason: Required[str]
    severity: NotRequired[str]
    options: NotRequired[list[str]]


class ApprovalGrantParams(TypedDict, total=False):
    command_id: Required[str]
    note: NotRequired[str]


class ApprovalDenyParams(TypedDict, total=False):
    command_id: Required[str]
    reason: Required[str]


class ApprovalConfigureParams(TypedDict, total=False):
    approval_mode: NotRequired[str]
    auto_approve_after_seconds: NotRequired[int | float | None]
    permission_overrides: NotRequired[list[dict[str, Any]]]
    operator_denied_primitives: NotRequired[list[str]]


class LockSetParams(TypedDict, total=False):
    dimension: Required[str]
    reason: NotRequired[str]


class LockClearParams(TypedDict, total=False):
    dimension: Required[str]
    reason: NotRequired[str]


class BudgetSetParams(TypedDict, total=False):
    max_tokens: NotRequired[int]
    max_cost_usd: NotRequired[int | float]
    max_wall_seconds: NotRequired[int]
    max_turns: NotRequired[int]


class BudgetShowParams(TypedDict, total=False):
    pass


class ObserveSessionParams(TypedDict, total=False):
    session_id: Required[str]
    agent_id: Required[str]
    state: Required[str]
    summary: NotRequired[str]


class AgentHeartbeatParams(TypedDict, total=False):
    agent_id: Required[str]
    session_id: Required[str]
    status: Required[str]
    progress_marker: NotRequired[str]


class AgentHealthChangedParams(TypedDict, total=False):
    agent_id: Required[str]
    previous_state: Required[str]
    new_state: Required[str]
    reason: Required[str]
    detector: NotRequired[str]
    evidence: NotRequired[dict[str, Any]]


class AgentUsageParams(TypedDict, total=False):
    agent_id: Required[str]
    input_tokens: Required[int]
    output_tokens: Required[int]
    cost_usd: NotRequired[int | float]
    tool_calls: NotRequired[int]
    turns: NotRequired[int]


class HealthCheckedParams(TypedDict, total=False):
    check_id: Required[str]
    verdict: Required[str]
    items: Required[list[dict[str, Any]]]
    cache_key: Required[str]
    cached: Required[bool]
    probe: NotRequired[dict[str, Any]]
    missing_capabilities: NotRequired[list[str]]
    harness_version: NotRequired[str]
    cost_usd: NotRequired[int | float]


class RunRecoveredParams(TypedDict, total=False):
    rebound_sessions: Required[dict[str, Any]]
    lost_agents: Required[list[Any]]
    rearmed_timers: Required[list[Any]]
    restored_plugins: Required[dict[str, Any]]
    orphan_sessions: NotRequired[list[Any]]
    pending_effects: NotRequired[dict[str, Any]]


class RunAbandonParams(TypedDict, total=False):
    reason: Required[str]


class LimitDetectedParams(TypedDict, total=False):
    agent_id: Required[str]
    limit_kind: Required[str]
    detail: Required[str]
    retry_after_seconds: NotRequired[int | float]
    session_id: NotRequired[str]


class TreeRecordedParams(TypedDict, total=False):
    op_id: Required[str]
    op: Required[str]
    outcome: NotRequired[dict[str, Any]]
    error: NotRequired[str]


class EvaluationCompletedParams(TypedDict, total=False):
    eval_id: Required[str]
    category: Required[str]
    at_seq: Required[int]
    artifact: NotRequired[dict[str, Any]]
    process: NotRequired[dict[str, Any]]
    recommended_action: NotRequired[str]
    purpose: NotRequired[str]
    binding_digest: NotRequired[str]
    outcome: NotRequired[str]
    error: NotRequired[dict[str, Any]]
    input_digests: NotRequired[dict[str, Any]]
    spec_digest: NotRequired[str]
    telemetry: NotRequired[dict[str, Any]]
    protected_path_violations: NotRequired[dict[str, Any]]
    checkpoint: NotRequired[dict[str, Any]]


class SubrunReportParams(TypedDict, total=False):
    child_run_id: Required[str]
    accepted: Required[bool]
    selected_candidate_id: NotRequired[str]
    rationale: NotRequired[str]
    protocol: NotRequired[str]


class ApprovalExpireParams(TypedDict, total=False):
    command_id: Required[str]
    after_seconds: NotRequired[int | float]


class DeadlineReachedParams(TypedDict, total=False):
    timer_id: Required[str]
    kind: Required[str]
    target_id: NotRequired[str]


ALL_PRIMITIVE_NAMES: frozenset[str] = frozenset(
    {
        "run.create",
        "run.pause",
        "run.resume",
        "run.terminate",
        "run.fork",
        "run.status",
        "objective.propose",
        "objective.amend",
        "objective.approve",
        "objective.show",
        "config.propose",
        "config.amend",
        "config.approve",
        "config.show",
        "agent.spawn",
        "agent.kill",
        "agent.restart",
        "agents.expand",
        "agents.reduce",
        "agent.send",
        "pairing.replace",
        "health.check",
        "health.status",
        "health.probe",
        "agent.nudge",
        "topology.reconfigure",
        "topology.show",
        "interaction.switch",
        "interaction.show",
        "decision.switch",
        "decision.request",
        "decision.result",
        "evaluation.request",
        "evaluation.checkpoint",
        "evaluation.show",
        "evaluation.configure",
        "message.send",
        "blackboard.post",
        "blackboard.read",
        "blackboard.claim",
        "candidate.publish",
        "candidate.approve",
        "candidate.object",
        "hypothesis.add",
        "hypothesis.dismiss",
        "hypothesis.reopen",
        "workspace.init",
        "workspace.bundle",
        "workspace.isolate",
        "workspace.share",
        "workspace.merge",
        "workspace.promote",
        "tree.create",
        "tree.checkout",
        "tree.branch",
        "tree.commit",
        "tree.merge",
        "tree.diff",
        "tree.promote",
        "tree.list",
        "escalate",
        "approval.grant",
        "approval.deny",
        "approval.configure",
        "lock.set",
        "lock.clear",
        "budget.set",
        "budget.show",
        "observe_session",
        "agent.heartbeat",
        "agent.health.changed",
        "agent.usage",
        "health.checked",
        "run.recovered",
        "run.abandon",
        "limit.detected",
        "tree.recorded",
        "evaluation.completed",
        "subrun.report",
        "approval.expire",
        "deadline.reached",
    }
)


INTERNAL_PRIMITIVE_NAMES: frozenset[str] = frozenset(
    {
        "agent.health.changed",
        "agent.heartbeat",
        "agent.usage",
        "approval.expire",
        "deadline.reached",
        "evaluation.completed",
        "health.checked",
        "limit.detected",
        "observe_session",
        "run.abandon",
        "run.recovered",
        "subrun.report",
        "tree.recorded",
    }
)


PRIMITIVE_PARAM_TYPES: Mapping[str, type[Any]] = MappingProxyType(
    {
        "run.create": RunCreateParams,
        "run.pause": RunPauseParams,
        "run.resume": RunResumeParams,
        "run.terminate": RunTerminateParams,
        "run.fork": RunForkParams,
        "run.status": RunStatusParams,
        "objective.propose": ObjectiveProposeParams,
        "objective.amend": ObjectiveAmendParams,
        "objective.approve": ObjectiveApproveParams,
        "objective.show": ObjectiveShowParams,
        "config.propose": ConfigProposeParams,
        "config.amend": ConfigAmendParams,
        "config.approve": ConfigApproveParams,
        "config.show": ConfigShowParams,
        "agent.spawn": AgentSpawnParams,
        "agent.kill": AgentKillParams,
        "agent.restart": AgentRestartParams,
        "agents.expand": AgentsExpandParams,
        "agents.reduce": AgentsReduceParams,
        "agent.send": AgentSendParams,
        "pairing.replace": PairingReplaceParams,
        "health.check": HealthCheckParams,
        "health.status": HealthStatusParams,
        "health.probe": HealthProbeParams,
        "agent.nudge": AgentNudgeParams,
        "topology.reconfigure": TopologyReconfigureParams,
        "topology.show": TopologyShowParams,
        "interaction.switch": InteractionSwitchParams,
        "interaction.show": InteractionShowParams,
        "decision.switch": DecisionSwitchParams,
        "decision.request": DecisionRequestParams,
        "decision.result": DecisionResultParams,
        "evaluation.request": EvaluationRequestParams,
        "evaluation.checkpoint": EvaluationCheckpointParams,
        "evaluation.show": EvaluationShowParams,
        "evaluation.configure": EvaluationConfigureParams,
        "message.send": MessageSendParams,
        "blackboard.post": BlackboardPostParams,
        "blackboard.read": BlackboardReadParams,
        "blackboard.claim": BlackboardClaimParams,
        "candidate.publish": CandidatePublishParams,
        "candidate.approve": CandidateApproveParams,
        "candidate.object": CandidateObjectParams,
        "hypothesis.add": HypothesisAddParams,
        "hypothesis.dismiss": HypothesisDismissParams,
        "hypothesis.reopen": HypothesisReopenParams,
        "workspace.init": WorkspaceInitParams,
        "workspace.bundle": WorkspaceBundleParams,
        "workspace.isolate": WorkspaceIsolateParams,
        "workspace.share": WorkspaceShareParams,
        "workspace.merge": WorkspaceMergeParams,
        "workspace.promote": WorkspacePromoteParams,
        "tree.create": TreeCreateParams,
        "tree.checkout": TreeCheckoutParams,
        "tree.branch": TreeBranchParams,
        "tree.commit": TreeCommitParams,
        "tree.merge": TreeMergeParams,
        "tree.diff": TreeDiffParams,
        "tree.promote": TreePromoteParams,
        "tree.list": TreeListParams,
        "escalate": EscalateParams,
        "approval.grant": ApprovalGrantParams,
        "approval.deny": ApprovalDenyParams,
        "approval.configure": ApprovalConfigureParams,
        "lock.set": LockSetParams,
        "lock.clear": LockClearParams,
        "budget.set": BudgetSetParams,
        "budget.show": BudgetShowParams,
        "observe_session": ObserveSessionParams,
        "agent.heartbeat": AgentHeartbeatParams,
        "agent.health.changed": AgentHealthChangedParams,
        "agent.usage": AgentUsageParams,
        "health.checked": HealthCheckedParams,
        "run.recovered": RunRecoveredParams,
        "run.abandon": RunAbandonParams,
        "limit.detected": LimitDetectedParams,
        "tree.recorded": TreeRecordedParams,
        "evaluation.completed": EvaluationCompletedParams,
        "subrun.report": SubrunReportParams,
        "approval.expire": ApprovalExpireParams,
        "deadline.reached": DeadlineReachedParams,
    }
)


__all__ = [
    "ALL_PRIMITIVE_NAMES",
    "INTERNAL_PRIMITIVE_NAMES",
    "PRIMITIVE_PARAM_TYPES",
    "PRIMITIVE_REGISTRY_VERSION",
    "AgentHealthChangedParams",
    "AgentHeartbeatParams",
    "AgentKillParams",
    "AgentNudgeParams",
    "AgentRestartParams",
    "AgentSendParams",
    "AgentSpawnParams",
    "AgentUsageParams",
    "AgentsExpandParams",
    "AgentsReduceParams",
    "ApprovalConfigureParams",
    "ApprovalDenyParams",
    "ApprovalExpireParams",
    "ApprovalGrantParams",
    "BlackboardClaimParams",
    "BlackboardPostParams",
    "BlackboardReadParams",
    "BudgetSetParams",
    "BudgetShowParams",
    "CandidateApproveParams",
    "CandidateObjectParams",
    "CandidatePublishParams",
    "ConfigAmendParams",
    "ConfigApproveParams",
    "ConfigProposeParams",
    "ConfigShowParams",
    "DeadlineReachedParams",
    "DecisionRequestParams",
    "DecisionResultParams",
    "DecisionSwitchParams",
    "EscalateParams",
    "EvaluationCheckpointParams",
    "EvaluationCompletedParams",
    "EvaluationConfigureParams",
    "EvaluationRequestParams",
    "EvaluationShowParams",
    "HealthCheckParams",
    "HealthCheckedParams",
    "HealthProbeParams",
    "HealthStatusParams",
    "HypothesisAddParams",
    "HypothesisDismissParams",
    "HypothesisReopenParams",
    "InteractionShowParams",
    "InteractionSwitchParams",
    "LimitDetectedParams",
    "LockClearParams",
    "LockSetParams",
    "MessageSendParams",
    "ObjectiveAmendParams",
    "ObjectiveApproveParams",
    "ObjectiveProposeParams",
    "ObjectiveShowParams",
    "ObserveSessionParams",
    "PairingReplaceParams",
    "PrimitiveName",
    "RunAbandonParams",
    "RunCreateParams",
    "RunForkParams",
    "RunPauseParams",
    "RunRecoveredParams",
    "RunResumeParams",
    "RunStatusParams",
    "RunTerminateParams",
    "SubrunReportParams",
    "TopologyReconfigureParams",
    "TopologyShowParams",
    "TreeBranchParams",
    "TreeCheckoutParams",
    "TreeCommitParams",
    "TreeCreateParams",
    "TreeDiffParams",
    "TreeListParams",
    "TreeMergeParams",
    "TreePromoteParams",
    "TreeRecordedParams",
    "WorkspaceBundleParams",
    "WorkspaceInitParams",
    "WorkspaceIsolateParams",
    "WorkspaceMergeParams",
    "WorkspacePromoteParams",
    "WorkspaceShareParams",
]
