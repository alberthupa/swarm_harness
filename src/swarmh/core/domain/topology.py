"""Pure domain topology graph model and enforcement matrix (M4-T2, M4-T3, arch §10.3, §17.1)."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from swarmh.core.domain.actor import ActorKind
from swarmh.core.domain.errors import TopologyViolationError


class TopologyKind(StrEnum):
    """All nine representable swarm communication topologies (arch_summary.md §10.3)."""

    SINGLETON = "singleton"
    ISOLATED = "isolated"
    STAR = "star"
    HIERARCHY = "hierarchy"
    LINEAR = "linear"
    SPARSE = "sparse"
    MESH = "mesh"
    BLACKBOARD = "blackboard"
    HYBRID = "hybrid"


V1_ACTIVE_TOPOLOGIES: frozenset[TopologyKind] = frozenset(
    {
        TopologyKind.ISOLATED,
        TopologyKind.STAR,
        TopologyKind.MESH,
        TopologyKind.BLACKBOARD,
    }
)

ALL_TOPOLOGIES: frozenset[TopologyKind] = frozenset(TopologyKind)

TASK_INFO_TOPICS: frozenset[str] = frozenset({"task", "task_info"})


class TopologyOperation(StrEnum):
    """Execution-plane operations governed by the topology matrix (arch_summary.md §10.3)."""

    MESSAGE_SEND = "message.send"
    MESSAGE_BROADCAST = "message.broadcast"
    BLACKBOARD_READ = "blackboard.read"
    BLACKBOARD_POST = "blackboard.post"
    BLACKBOARD_CLAIM = "blackboard.claim"
    CANDIDATE_PUBLISH = "candidate.publish"
    CANDIDATE_READ = "candidate.read"
    CANDIDATE_APPROVE = "candidate.approve"
    CANDIDATE_OBJECT = "candidate.object"
    HYPOTHESIS_ADD = "hypothesis.add"
    HYPOTHESIS_READ = "hypothesis.read"
    HYPOTHESIS_DISMISS = "hypothesis.dismiss"
    HYPOTHESIS_REOPEN = "hypothesis.reopen"


@dataclass(frozen=True, slots=True)
class TopologyDecision:
    """Typed allow/deny outcome from TopologyGraph.evaluate."""

    allowed: bool
    reason: str
    code: str = "allowed"

    @classmethod
    def allow(cls, reason: str = "allowed") -> TopologyDecision:
        return cls(allowed=True, reason=reason, code="allowed")

    @classmethod
    def deny(cls, reason: str, *, code: str = "topology_denied") -> TopologyDecision:
        return cls(allowed=False, reason=reason, code=code)


@dataclass(frozen=True, slots=True)
class TopologyConfig:
    """Declarative input configuration converted into a TopologyGraph via `config -> graph`."""

    kind: TopologyKind
    agents: tuple[str, ...] = ()
    roles: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    edges: tuple[tuple[str, str], ...] = ()
    hub: str | None = None
    parents: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    stages: tuple[tuple[str, ...], ...] = ()
    subgraphs: tuple[TopologyConfig, ...] = ()
    blackboard_slices: Mapping[str, tuple[str, ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    allow_peer_candidate_read: bool | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "agents", tuple(str(a) for a in self.agents))
        if not isinstance(self.roles, MappingProxyType):
            object.__setattr__(
                self,
                "roles",
                MappingProxyType({str(k): str(v) for k, v in sorted(self.roles.items())}),
            )
        object.__setattr__(
            self,
            "edges",
            tuple((str(a), str(b)) for a, b in self.edges),
        )
        if not isinstance(self.parents, MappingProxyType):
            object.__setattr__(
                self,
                "parents",
                MappingProxyType({str(k): str(v) for k, v in sorted(self.parents.items())}),
            )
        object.__setattr__(
            self,
            "stages",
            tuple(tuple(str(a) for a in stage) for stage in self.stages),
        )
        if not isinstance(self.blackboard_slices, MappingProxyType):
            object.__setattr__(
                self,
                "blackboard_slices",
                MappingProxyType(
                    {
                        str(k): tuple(str(t) for t in v)
                        for k, v in sorted(self.blackboard_slices.items())
                    }
                ),
            )


@dataclass(frozen=True, slots=True)
class TopologyGraph:
    """Immutable communication graph enforcing arch_summary.md §10.3."""

    kind: TopologyKind
    nodes: frozenset[str] = field(default_factory=frozenset)
    edges: frozenset[tuple[str, str]] = field(default_factory=frozenset)
    roles: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    hub: str | None = None
    parents: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    stages: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({}))
    blackboard_slices: Mapping[str, frozenset[str]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    subgraphs: tuple[TopologyGraph, ...] = ()
    allow_peer_candidate_read: bool = True
    revision: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.roles, MappingProxyType):
            object.__setattr__(
                self,
                "roles",
                MappingProxyType({str(k): str(v) for k, v in sorted(self.roles.items())}),
            )
        if not isinstance(self.parents, MappingProxyType):
            object.__setattr__(
                self,
                "parents",
                MappingProxyType({str(k): str(v) for k, v in sorted(self.parents.items())}),
            )
        if not isinstance(self.stages, MappingProxyType):
            object.__setattr__(
                self,
                "stages",
                MappingProxyType({str(k): int(v) for k, v in sorted(self.stages.items())}),
            )
        if not isinstance(self.blackboard_slices, MappingProxyType):
            object.__setattr__(
                self,
                "blackboard_slices",
                MappingProxyType(
                    {
                        str(k): frozenset(str(t) for t in v)
                        for k, v in self.blackboard_slices.items()
                    }
                ),
            )

    def can_message(self, caller: str, target: str) -> bool:
        """Return True iff `caller` is allowed to send a direct message to `target`."""
        return self.evaluate(caller, TopologyOperation.MESSAGE_SEND, target).allowed

    def neighbors(self, agent_id: str) -> frozenset[str]:
        """Return outbound messaging neighbors of `agent_id`."""
        return frozenset(b for a, b in self.edges if a == agent_id)

    def parent_of(self, agent_id: str) -> str | None:
        """Return the direct parent of `agent_id` in a hierarchy topology, if any."""
        return self.parents.get(agent_id)

    def children_of(self, agent_id: str) -> tuple[str, ...]:
        """Return direct children of `agent_id` in a hierarchy topology."""
        return tuple(sorted(child for child, parent in self.parents.items() if parent == agent_id))

    def root_agents(self) -> tuple[str, ...]:
        """Return the root/hub agent(s) for star or hierarchy topologies."""
        if self.kind is TopologyKind.STAR and self.hub is not None:
            return (self.hub,)
        if self.kind is TopologyKind.HIERARCHY:
            return tuple(sorted(n for n in self.nodes if n not in self.parents))
        return ()

    def _is_descendant(self, ancestor: str, node: str) -> bool:
        cur = self.parents.get(node)
        seen: set[str] = set()
        while cur is not None and cur not in seen:
            if cur == ancestor:
                return True
            seen.add(cur)
            cur = self.parents.get(cur)
        return False

    def _spoke_allowed_topics(self, agent_id: str) -> frozenset[str]:
        explicit = self.blackboard_slices.get(agent_id, frozenset())
        defaults = frozenset({f"agent:{agent_id}", f"spoke:{agent_id}", agent_id})
        return explicit | defaults

    def evaluate(
        self,
        caller: str,
        operation: TopologyOperation,
        target: str | None = None,
        *,
        target_owner: str | None = None,
        namespace: str | None = None,
        caller_kind: ActorKind = ActorKind.SWARM_AGENT,
    ) -> TopologyDecision:
        """Evaluate `(caller, operation, target)` against the arch §10.3 topology matrix."""
        # Non-agent principals (user, operator, policy, service) are not bounded by peer topology.
        if caller_kind is not ActorKind.SWARM_AGENT:
            return TopologyDecision.allow(f"non_agent_actor:{caller_kind.value}")

        if self.kind is TopologyKind.HYBRID:
            return self._evaluate_hybrid(
                caller,
                operation,
                target=target,
                target_owner=target_owner,
                namespace=namespace,
            )

        if self.nodes and caller not in self.nodes:
            return TopologyDecision.deny(
                f"Agent '{caller}' is not a member of the active '{self.kind.value}' topology",
                code="caller_not_in_topology",
            )

        if operation in {TopologyOperation.MESSAGE_SEND, TopologyOperation.MESSAGE_BROADCAST}:
            return self._eval_message(caller, operation, target)
        if operation in {
            TopologyOperation.BLACKBOARD_READ,
            TopologyOperation.BLACKBOARD_POST,
            TopologyOperation.BLACKBOARD_CLAIM,
        }:
            return self._eval_blackboard(
                caller, operation, namespace=namespace, target_owner=target_owner
            )
        if operation in {
            TopologyOperation.CANDIDATE_PUBLISH,
            TopologyOperation.CANDIDATE_READ,
            TopologyOperation.CANDIDATE_APPROVE,
            TopologyOperation.CANDIDATE_OBJECT,
        }:
            return self._eval_candidate(caller, operation, target_owner=target_owner)
        return self._eval_hypothesis(caller, operation, target_owner=target_owner)

    def _evaluate_hybrid(
        self,
        caller: str,
        operation: TopologyOperation,
        *,
        target: str | None,
        target_owner: str | None,
        namespace: str | None,
    ) -> TopologyDecision:
        if (
            operation is TopologyOperation.MESSAGE_SEND
            and target is not None
            and (caller, target) in self.edges
        ):
            return TopologyDecision.allow("hybrid_bridge_edge")

        member_subgraphs = [sg for sg in self.subgraphs if caller in sg.nodes]
        if not member_subgraphs:
            return TopologyDecision.deny(
                f"Agent '{caller}' is not assigned to any subgraph in hybrid topology",
                code="caller_not_in_topology",
            )
        reasons: list[str] = []
        for sg in member_subgraphs:
            dec = sg.evaluate(
                caller,
                operation,
                target=target,
                target_owner=target_owner,
                namespace=namespace,
                caller_kind=ActorKind.SWARM_AGENT,
            )
            if dec.allowed:
                return TopologyDecision.allow(f"hybrid_subgraph:{sg.kind.value}")
            reasons.append(dec.reason)
        return TopologyDecision.deny(
            f"Hybrid topology denied '{operation.value}' for '{caller}': {'; '.join(reasons)}",
            code="topology_denied",
        )

    def _eval_message(
        self,
        caller: str,
        operation: TopologyOperation,
        target: str | None,
    ) -> TopologyDecision:
        if self.kind is TopologyKind.SINGLETON:
            return TopologyDecision.deny(
                "Singleton topology has no peer messaging paths",
                code="topology_denied",
            )
        if self.kind is TopologyKind.ISOLATED:
            return TopologyDecision.deny(
                "Isolated topology blocks all inter-agent messaging",
                code="topology_denied",
            )
        if self.kind is TopologyKind.BLACKBOARD:
            return TopologyDecision.deny(
                "Blackboard topology blocks private direct messages; coordinate via blackboard",
                code="topology_denied",
            )

        if operation is TopologyOperation.MESSAGE_BROADCAST:
            if self.kind is TopologyKind.MESH:
                return TopologyDecision.allow("mesh_broadcast")
            if self.kind is TopologyKind.STAR:
                if caller == self.hub:
                    return TopologyDecision.allow("star_hub_broadcast")
                return TopologyDecision.deny(
                    f"Star topology only permits hub '{self.hub}' to broadcast; "
                    f"spoke '{caller}' denied",
                    code="topology_denied",
                )
            return TopologyDecision.deny(
                f"Topology '{self.kind.value}' does not permit broadcast messaging",
                code="topology_denied",
            )

        # Direct MESSAGE_SEND
        if target is None or target == caller:
            return TopologyDecision.deny(
                f"Invalid direct message target '{target}' for caller '{caller}'",
                code="invalid_target",
            )
        if self.nodes and target not in self.nodes:
            return TopologyDecision.deny(
                f"Target '{target}' is not in the active '{self.kind.value}' topology",
                code="unknown_target",
            )

        if self.kind is TopologyKind.MESH:
            return TopologyDecision.allow("mesh_any_to_any")
        if self.kind is TopologyKind.STAR:
            if caller == self.hub or target == self.hub:
                return TopologyDecision.allow("star_hub_spoke")
            return TopologyDecision.deny(
                f"Star topology blocks spoke-to-spoke message '{caller}' -> '{target}' "
                f"(hub is '{self.hub}')",
                code="topology_denied",
            )
        if self.kind is TopologyKind.HIERARCHY:
            if self.parents.get(caller) == target or self.parents.get(target) == caller:
                return TopologyDecision.allow("hierarchy_parent_child")
            return TopologyDecision.deny(
                f"Hierarchy topology permits only parent<->child messages; "
                f"'{caller}' -> '{target}' denied",
                code="topology_denied",
            )
        if self.kind is TopologyKind.LINEAR:
            src_stage = self.stages.get(caller)
            dst_stage = self.stages.get(target)
            if src_stage is not None and dst_stage is not None and dst_stage == src_stage + 1:
                return TopologyDecision.allow("linear_forward_stage")
            return TopologyDecision.deny(
                f"Linear topology permits only stage i -> i+1 messages; "
                f"'{caller}' (stage {src_stage}) -> '{target}' (stage {dst_stage}) denied",
                code="topology_denied",
            )
        if self.kind is TopologyKind.SPARSE:
            if (caller, target) in self.edges:
                return TopologyDecision.allow("sparse_directed_edge")
            return TopologyDecision.deny(
                f"Sparse topology has no directed edge '{caller}' -> '{target}'",
                code="topology_denied",
            )
        return TopologyDecision.deny(
            f"Messaging denied in topology '{self.kind.value}'",
            code="topology_denied",
        )

    def _eval_blackboard(
        self,
        caller: str,
        operation: TopologyOperation,
        *,
        namespace: str | None,
        target_owner: str | None = None,
    ) -> TopologyDecision:
        if self.kind is TopologyKind.SINGLETON:
            return TopologyDecision.allow("singleton_scratchpad")
        if self.kind in {TopologyKind.MESH, TopologyKind.BLACKBOARD}:
            return TopologyDecision.allow(f"{self.kind.value}_shared_blackboard")

        if self.kind is TopologyKind.ISOLATED:
            if operation is TopologyOperation.BLACKBOARD_READ and (
                namespace is None or namespace in TASK_INFO_TOPICS
            ):
                return TopologyDecision.allow("isolated_task_info_read_only")
            return TopologyDecision.deny(
                f"Isolated topology blocks '{operation.value}' on topic '{namespace}' "
                "(read-only task info only)",
                code="topology_denied",
            )

        if self.kind is TopologyKind.STAR:
            if caller == self.hub:
                return TopologyDecision.allow("star_hub_full_blackboard")
            allowed_topics = self._spoke_allowed_topics(caller)
            if operation is TopologyOperation.BLACKBOARD_READ and (
                namespace is None or namespace in TASK_INFO_TOPICS or namespace in allowed_topics
            ):
                return TopologyDecision.allow("star_spoke_assigned_slice_read")
            if (
                operation is TopologyOperation.BLACKBOARD_CLAIM
                and namespace in TASK_INFO_TOPICS
                and (target_owner is None or target_owner == self.hub or target_owner == caller)
            ):
                return TopologyDecision.allow("star_spoke_task_claim")
            if namespace is not None and namespace in allowed_topics:
                return TopologyDecision.allow("star_spoke_assigned_slice")
            return TopologyDecision.deny(
                f"Star topology restricts spoke '{caller}' blackboard '{operation.value}' "
                f"to assigned slice {sorted(allowed_topics)}, denied topic '{namespace}'",
                code="topology_denied",
            )

        if self.kind is TopologyKind.HIERARCHY:
            allowed_ns = self.blackboard_slices.get(caller, frozenset()) | {
                f"subtree:{caller}",
                f"agent:{caller}",
                caller,
            }
            if namespace is None and operation is TopologyOperation.BLACKBOARD_READ:
                return TopologyDecision.allow("hierarchy_scoped_read")
            if operation is TopologyOperation.BLACKBOARD_CLAIM and namespace in TASK_INFO_TOPICS:
                if (
                    target_owner is None
                    or target_owner == caller
                    or self._is_descendant(target_owner, caller)
                ):
                    return TopologyDecision.allow("hierarchy_ancestor_task_claim")
                return TopologyDecision.deny(
                    f"Hierarchy topology permits '{caller}' to claim tasks only from ancestors; "
                    f"denied task owned by '{target_owner}'",
                    code="topology_denied",
                )
            if namespace is not None and (
                namespace in allowed_ns
                or namespace in TASK_INFO_TOPICS
                or any(
                    namespace in {f"subtree:{child}", f"agent:{child}", child}
                    for child in self.nodes
                    if self._is_descendant(caller, child)
                )
            ):
                return TopologyDecision.allow("hierarchy_subtree_board")
            return TopologyDecision.deny(
                f"Hierarchy topology restricts '{caller}' to subtree boards; "
                f"denied topic '{namespace}'",
                code="topology_denied",
            )

        if self.kind is TopologyKind.LINEAR:
            stage = self.stages.get(caller)
            if stage is None:
                return TopologyDecision.deny(
                    f"Agent '{caller}' has no assigned stage in linear topology",
                    code="topology_denied",
                )
            own_topic = f"stage:{stage}"
            prev_topic = f"stage:{stage - 1}"
            if operation is TopologyOperation.BLACKBOARD_READ:
                if namespace is None or namespace in (TASK_INFO_TOPICS | {own_topic, prev_topic}):
                    return TopologyDecision.allow("linear_stage_read")
                return TopologyDecision.deny(
                    f"Linear topology stage {stage} may only read '{prev_topic}'/'{own_topic}', "
                    f"denied '{namespace}'",
                    code="topology_denied",
                )
            if namespace == own_topic:
                return TopologyDecision.allow("linear_stage_write")
            return TopologyDecision.deny(
                f"Linear topology stage {stage} may only write to '{own_topic}', "
                f"denied '{namespace}'",
                code="topology_denied",
            )

        if self.kind is TopologyKind.SPARSE:
            permitted_peers = (
                {caller}
                | {b for a, b in self.edges if a == caller}
                | {a for a, b in self.edges if b == caller}
            )
            allowed_topics = (
                self.blackboard_slices.get(caller, frozenset())
                | {f"agent:{p}" for p in permitted_peers}
                | {f"edge:{a}:{b}" for a, b in self.edges if caller in {a, b}}
            )
            if operation is TopologyOperation.BLACKBOARD_READ and (
                namespace is None or namespace in TASK_INFO_TOPICS or namespace in allowed_topics
            ):
                return TopologyDecision.allow("sparse_edge_scoped_read")
            if namespace is not None and namespace in allowed_topics:
                return TopologyDecision.allow("sparse_edge_scoped_write")
            return TopologyDecision.deny(
                f"Sparse topology restricts blackboard topic '{namespace}' to edge-scoped topics",
                code="topology_denied",
            )

        return TopologyDecision.deny(
            f"Blackboard '{operation.value}' denied in topology '{self.kind.value}'",
            code="topology_denied",
        )

    def _eval_candidate(
        self,
        caller: str,
        operation: TopologyOperation,
        *,
        target_owner: str | None,
    ) -> TopologyDecision:
        if operation is TopologyOperation.CANDIDATE_PUBLISH:
            return TopologyDecision.allow("publish_own_candidate")

        is_own = target_owner is None or target_owner == caller

        if self.kind is TopologyKind.SINGLETON:
            if is_own:
                return TopologyDecision.allow("singleton_own_candidate")
            return TopologyDecision.deny(
                "Singleton topology has no peer candidates",
                code="topology_denied",
            )
        if self.kind is TopologyKind.ISOLATED:
            if is_own:
                return TopologyDecision.allow("isolated_own_candidate")
            return TopologyDecision.deny(
                f"Isolated topology blocks peer candidate '{operation.value}' "
                f"(caller='{caller}', owner='{target_owner}')",
                code="topology_denied",
            )
        if self.kind is TopologyKind.STAR:
            if caller == self.hub or is_own:
                return TopologyDecision.allow("star_hub_or_own_candidate")
            return TopologyDecision.deny(
                f"Star topology restricts spokes to own candidates; "
                f"spoke '{caller}' cannot access '{target_owner}' candidate",
                code="topology_denied",
            )
        if self.kind is TopologyKind.HIERARCHY:
            if is_own or (target_owner is not None and self._is_descendant(caller, target_owner)):
                return TopologyDecision.allow("hierarchy_parent_reads_child_candidate")
            return TopologyDecision.deny(
                f"Hierarchy topology allows parents to read child candidates only; "
                f"'{caller}' denied access to '{target_owner}'",
                code="topology_denied",
            )
        if self.kind is TopologyKind.LINEAR:
            if is_own:
                return TopologyDecision.allow("linear_own_candidate")
            caller_stage = self.stages.get(caller)
            owner_stage = self.stages.get(target_owner) if target_owner is not None else None
            if (
                caller_stage is not None
                and owner_stage is not None
                and owner_stage == caller_stage - 1
            ):
                return TopologyDecision.allow("linear_predecessor_candidate")
            return TopologyDecision.deny(
                f"Linear topology permits reading immediate predecessor candidate only; "
                f"'{caller}' (stage {caller_stage}) denied '{target_owner}' (stage {owner_stage})",
                code="topology_denied",
            )
        if self.kind is TopologyKind.SPARSE:
            if is_own or (
                target_owner is not None
                and ((target_owner, caller) in self.edges or (caller, target_owner) in self.edges)
            ):
                return TopologyDecision.allow("sparse_permitted_neighbor_candidate")
            return TopologyDecision.deny(
                f"Sparse topology blocks candidate access between non-neighbors "
                f"'{caller}' and '{target_owner}'",
                code="topology_denied",
            )
        if self.kind is TopologyKind.MESH:
            if is_own or self.allow_peer_candidate_read:
                return TopologyDecision.allow("mesh_candidate_access")
            return TopologyDecision.deny(
                "Mesh topology configured with allow_peer_candidate_read=False",
                code="topology_denied",
            )
        if self.kind is TopologyKind.BLACKBOARD:
            return TopologyDecision.allow("blackboard_shared_candidates")
        return TopologyDecision.deny(
            f"Candidate '{operation.value}' denied in topology '{self.kind.value}'",
            code="topology_denied",
        )

    def _eval_hypothesis(
        self,
        caller: str,
        operation: TopologyOperation,
        *,
        target_owner: str | None,
    ) -> TopologyDecision:
        if operation is TopologyOperation.HYPOTHESIS_ADD:
            return TopologyDecision.allow("hypothesis_create_own")

        is_own = target_owner is None or target_owner == caller

        if self.kind in {TopologyKind.SINGLETON, TopologyKind.MESH, TopologyKind.BLACKBOARD}:
            return TopologyDecision.allow(f"{self.kind.value}_shared_hypotheses")
        if self.kind is TopologyKind.ISOLATED:
            if is_own:
                return TopologyDecision.allow("isolated_own_hypothesis")
            return TopologyDecision.deny(
                f"Isolated topology allows creating/managing own hypotheses only; "
                f"'{caller}' denied '{operation.value}' on '{target_owner}'",
                code="topology_denied",
            )
        if self.kind is TopologyKind.STAR:
            if caller == self.hub or is_own:
                return TopologyDecision.allow("star_hub_curates_or_own")
            return TopologyDecision.deny(
                f"Star topology reserves peer hypothesis curation to hub '{self.hub}'; "
                f"spoke '{caller}' denied '{operation.value}'",
                code="topology_denied",
            )
        if self.kind is TopologyKind.HIERARCHY:
            if is_own or (target_owner is not None and self._is_descendant(caller, target_owner)):
                return TopologyDecision.allow("hierarchy_upward_hypothesis")
            return TopologyDecision.deny(
                f"Hierarchy topology aggregates hypotheses upward only; "
                f"'{caller}' denied '{operation.value}' on '{target_owner}'",
                code="topology_denied",
            )
        if self.kind is TopologyKind.LINEAR:
            if is_own:
                return TopologyDecision.allow("linear_own_hypothesis")
            caller_stage = self.stages.get(caller)
            owner_stage = self.stages.get(target_owner) if target_owner is not None else None
            if caller_stage is not None and owner_stage is not None and owner_stage <= caller_stage:
                return TopologyDecision.allow("linear_forward_hypothesis")
            return TopologyDecision.deny(
                f"Linear topology passes hypotheses forward only; "
                f"'{caller}' (stage {caller_stage}) denied '{target_owner}' (stage {owner_stage})",
                code="topology_denied",
            )
        if self.kind is TopologyKind.SPARSE:
            if is_own or (
                target_owner is not None
                and ((target_owner, caller) in self.edges or (caller, target_owner) in self.edges)
            ):
                return TopologyDecision.allow("sparse_edge_scoped_hypothesis")
            return TopologyDecision.deny(
                f"Sparse topology scopes hypothesis access to permitted edges; "
                f"'{caller}' denied '{target_owner}'",
                code="topology_denied",
            )
        return TopologyDecision.deny(
            f"Hypothesis '{operation.value}' denied in topology '{self.kind.value}'",
            code="topology_denied",
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "revision": self.revision,
            "nodes": sorted(self.nodes),
            "edges": [[a, b] for a, b in sorted(self.edges)],
            "roles": dict(self.roles),
            "hub": self.hub,
            "parents": dict(self.parents),
            "stages": dict(self.stages),
            "blackboard_slices": {k: sorted(v) for k, v in sorted(self.blackboard_slices.items())},
            "subgraphs": [sg.to_dict() for sg in self.subgraphs],
            "allow_peer_candidate_read": self.allow_peer_candidate_read,
        }


def _check_hierarchy_acyclic(parents: Mapping[str, str]) -> None:
    for node in parents:
        seen: set[str] = {node}
        cur = parents.get(node)
        while cur is not None:
            if cur in seen:
                msg = f"Hierarchy topology contains a cycle involving '{cur}'"
                raise TopologyViolationError(msg)
            seen.add(cur)
            cur = parents.get(cur)


def build_topology_graph(config: TopologyConfig, *, revision: int = 0) -> TopologyGraph:
    """Pure `config -> graph` constructor supporting all nine arch §10.3 topologies."""
    nodes: set[str] = set(config.agents)
    nodes.update(config.roles.keys())
    for a, b in config.edges:
        nodes.add(a)
        nodes.add(b)
    if config.hub is not None:
        nodes.add(config.hub)
    for child, parent in config.parents.items():
        nodes.add(child)
        nodes.add(parent)
    for stage in config.stages:
        nodes.update(stage)

    slices = {k: frozenset(v) for k, v in config.blackboard_slices.items()}
    allow_peer_cand = (
        True if config.allow_peer_candidate_read is None else config.allow_peer_candidate_read
    )
    kind = config.kind

    if kind is TopologyKind.SINGLETON:
        if len(nodes) > 1:
            msg = f"Singleton topology permits at most 1 agent, got {sorted(nodes)}"
            raise TopologyViolationError(msg)
        return TopologyGraph(
            kind=kind,
            nodes=frozenset(nodes),
            edges=frozenset(),
            roles=copy.deepcopy(dict(config.roles)),
            blackboard_slices=slices,
            allow_peer_candidate_read=False,
            revision=revision,
        )

    if kind is TopologyKind.ISOLATED:
        return TopologyGraph(
            kind=kind,
            nodes=frozenset(nodes),
            edges=frozenset(),
            roles=copy.deepcopy(dict(config.roles)),
            blackboard_slices=slices,
            allow_peer_candidate_read=False,
            revision=revision,
        )

    if kind is TopologyKind.BLACKBOARD:
        return TopologyGraph(
            kind=kind,
            nodes=frozenset(nodes),
            edges=frozenset(),
            roles=copy.deepcopy(dict(config.roles)),
            blackboard_slices=slices,
            allow_peer_candidate_read=True,
            revision=revision,
        )

    if kind is TopologyKind.MESH:
        mesh_edges = frozenset((a, b) for a in nodes for b in nodes if a != b)
        return TopologyGraph(
            kind=kind,
            nodes=frozenset(nodes),
            edges=mesh_edges,
            roles=copy.deepcopy(dict(config.roles)),
            blackboard_slices=slices,
            allow_peer_candidate_read=allow_peer_cand,
            revision=revision,
        )

    if kind is TopologyKind.STAR:
        hub = config.hub
        if hub is None:
            hub_candidates = [a for a, role in config.roles.items() if role == "hub"]
            if len(hub_candidates) > 1:
                msg = f"Star topology cannot have multiple hubs: {sorted(hub_candidates)}"
                raise TopologyViolationError(msg)
            if len(hub_candidates) == 1:
                hub = hub_candidates[0]
        if hub is None and nodes:
            msg = "Star topology requires a hub (specify hub=... or roles={agent: 'hub'})"
            raise TopologyViolationError(msg)
        star_edges: set[tuple[str, str]] = set()
        if hub is not None:
            for member in nodes:
                if member != hub:
                    star_edges.add((hub, member))
                    star_edges.add((member, hub))
        roles = dict(config.roles)
        if hub is not None:
            roles.setdefault(hub, "hub")
            for member in nodes:
                if member != hub:
                    roles.setdefault(member, "spoke")
        return TopologyGraph(
            kind=kind,
            nodes=frozenset(nodes),
            edges=frozenset(star_edges),
            roles=roles,
            hub=hub,
            blackboard_slices=slices,
            allow_peer_candidate_read=False,
            revision=revision,
        )

    if kind is TopologyKind.HIERARCHY:
        parents = dict(config.parents)
        if not parents and config.edges:
            for parent, child in config.edges:
                if child in parents and parents[child] != parent:
                    msg = f"Hierarchy child '{child}' cannot have multiple parents"
                    raise TopologyViolationError(msg)
                parents[child] = parent
        _check_hierarchy_acyclic(parents)
        hier_edges: set[tuple[str, str]] = set()
        for child, parent in parents.items():
            hier_edges.add((parent, child))
            hier_edges.add((child, parent))
        return TopologyGraph(
            kind=kind,
            nodes=frozenset(nodes),
            edges=frozenset(hier_edges),
            roles=copy.deepcopy(dict(config.roles)),
            parents=parents,
            blackboard_slices=slices,
            allow_peer_candidate_read=False,
            revision=revision,
        )

    if kind is TopologyKind.LINEAR:
        stage_map: dict[str, int] = {}
        ordered_stages: list[tuple[str, ...]] = []
        if config.stages:
            for idx, group in enumerate(config.stages):
                ordered_stages.append(group)
                for member in group:
                    stage_map[member] = idx
        elif any(r.startswith("stage:") for r in config.roles.values()):
            by_idx: dict[int, list[str]] = {}
            for member, role in sorted(config.roles.items()):
                if role.startswith("stage:"):
                    idx = int(role.split(":", 1)[1])
                    by_idx.setdefault(idx, []).append(member)
                    stage_map[member] = idx
            for idx in sorted(by_idx.keys()):
                ordered_stages.append(tuple(by_idx[idx]))
        else:
            for idx, member in enumerate(config.agents):
                ordered_stages.append((member,))
                stage_map[member] = idx

        linear_edges: set[tuple[str, str]] = set()
        for idx in range(len(ordered_stages) - 1):
            for src in ordered_stages[idx]:
                for dst in ordered_stages[idx + 1]:
                    if src != dst:
                        linear_edges.add((src, dst))
        return TopologyGraph(
            kind=kind,
            nodes=frozenset(nodes),
            edges=frozenset(linear_edges),
            roles=copy.deepcopy(dict(config.roles)),
            stages=stage_map,
            blackboard_slices=slices,
            allow_peer_candidate_read=False,
            revision=revision,
        )

    if kind is TopologyKind.SPARSE:
        sparse_edges = frozenset((a, b) for a, b in config.edges if a != b)
        return TopologyGraph(
            kind=kind,
            nodes=frozenset(nodes),
            edges=sparse_edges,
            roles=copy.deepcopy(dict(config.roles)),
            blackboard_slices=slices,
            allow_peer_candidate_read=False,
            revision=revision,
        )

    # TopologyKind.HYBRID
    built_subgraphs = tuple(
        build_topology_graph(sub_cfg, revision=revision) for sub_cfg in config.subgraphs
    )
    hybrid_nodes: set[str] = set(nodes)
    hybrid_edges: set[tuple[str, str]] = set((a, b) for a, b in config.edges if a != b)
    for sg in built_subgraphs:
        hybrid_nodes.update(sg.nodes)
        hybrid_edges.update(sg.edges)
    return TopologyGraph(
        kind=kind,
        nodes=frozenset(hybrid_nodes),
        edges=frozenset(hybrid_edges),
        roles=copy.deepcopy(dict(config.roles)),
        blackboard_slices=slices,
        subgraphs=built_subgraphs,
        allow_peer_candidate_read=allow_peer_cand,
        revision=revision,
    )


_SPEC_KEYS: tuple[str, ...] = (
    "edges",
    "hub",
    "parents",
    "stages",
    "subgraphs",
    "blackboard_slices",
    "allow_peer_candidate_read",
)


def _spec_edges(raw: Any) -> list[list[str]]:
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[list[str]] = []
    for item in raw:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            out.append([str(item[0]), str(item[1])])
        elif isinstance(item, Mapping) and "from" in item and "to" in item:
            out.append([str(item["from"]), str(item["to"])])
        else:
            msg = f"Invalid topology edge entry: {item!r}"
            raise TopologyViolationError(msg)
    return out


def normalize_topology_spec(raw: Mapping[str, Any], *, nested: bool = False) -> dict[str, Any]:
    """Validate + canonicalize declarative topology inputs into a JSON-safe spec (M9-T1).

    The spec is what `topology.reconfigured` records, so hierarchy parents, linear stages, sparse
    edges and hybrid subgraphs survive replay and rebuild the identical graph. Subgraph entries
    (hybrid only) carry their own `graph` kind and explicit `agents`.
    """
    spec: dict[str, Any] = {}
    if "edges" in raw and raw["edges"] is not None:
        spec["edges"] = _spec_edges(raw["edges"])
    if raw.get("hub") is not None:
        spec["hub"] = str(raw["hub"])
    parents = raw.get("parents")
    if parents is not None:
        if not isinstance(parents, Mapping):
            msg = "Topology 'parents' must be an object mapping child -> parent"
            raise TopologyViolationError(msg)
        spec["parents"] = {str(k): str(v) for k, v in sorted(parents.items())}
    stages = raw.get("stages")
    if stages is not None:
        if not isinstance(stages, (list, tuple)):
            msg = "Topology 'stages' must be an array of stages"
            raise TopologyViolationError(msg)
        spec["stages"] = [
            [str(a) for a in stage] if isinstance(stage, (list, tuple)) else [str(stage)]
            for stage in stages
        ]
    slices = raw.get("blackboard_slices")
    if slices is not None:
        if not isinstance(slices, Mapping):
            msg = "Topology 'blackboard_slices' must be an object"
            raise TopologyViolationError(msg)
        spec["blackboard_slices"] = {
            str(k): sorted(str(t) for t in v) for k, v in sorted(slices.items())
        }
    if raw.get("allow_peer_candidate_read") is not None:
        spec["allow_peer_candidate_read"] = bool(raw["allow_peer_candidate_read"])
    subgraphs = raw.get("subgraphs")
    if subgraphs is not None:
        if nested:
            msg = "Hybrid subgraphs cannot nest further subgraphs"
            raise TopologyViolationError(msg)
        if not isinstance(subgraphs, (list, tuple)):
            msg = "Topology 'subgraphs' must be an array of subgraph objects"
            raise TopologyViolationError(msg)
        subs: list[dict[str, Any]] = []
        for item in subgraphs:
            if not isinstance(item, Mapping) or "graph" not in item:
                msg = f"Hybrid subgraph needs a 'graph' kind: {item!r}"
                raise TopologyViolationError(msg)
            try:
                sub_kind = TopologyKind(str(item["graph"]))
            except ValueError as exc:
                msg = f"Unknown hybrid subgraph kind '{item['graph']}'"
                raise TopologyViolationError(msg) from exc
            if sub_kind is TopologyKind.HYBRID:
                msg = "A hybrid subgraph cannot itself be hybrid"
                raise TopologyViolationError(msg)
            sub = normalize_topology_spec(item, nested=True)
            sub["graph"] = sub_kind.value
            sub["agents"] = sorted({str(a) for a in item.get("agents", ())})
            if isinstance(item.get("roles"), Mapping):
                sub["roles"] = {str(k): str(v) for k, v in sorted(item["roles"].items())}
            subs.append(sub)
        spec["subgraphs"] = subs
    return spec


def topology_config_from_spec(
    kind: TopologyKind,
    spec: Mapping[str, Any],
    *,
    agents: tuple[str, ...] = (),
    roles: Mapping[str, str] | None = None,
) -> TopologyConfig:
    """Rebuild a TopologyConfig from a recorded spec plus the live roster (pure, M9-T1)."""
    subgraphs = tuple(
        topology_config_from_spec(
            TopologyKind(str(sub["graph"])),
            sub,
            agents=tuple(str(a) for a in sub.get("agents", ())),
            roles={str(k): str(v) for k, v in dict(sub.get("roles", {})).items()},
        )
        for sub in spec.get("subgraphs", ())
    )
    return TopologyConfig(
        kind=kind,
        agents=agents,
        roles=dict(roles) if roles is not None else {},
        edges=tuple((str(a), str(b)) for a, b in spec.get("edges", ())),
        hub=str(spec["hub"]) if spec.get("hub") is not None else None,
        parents={str(k): str(v) for k, v in dict(spec.get("parents", {})).items()},
        stages=tuple(tuple(str(a) for a in st) for st in spec.get("stages", ())),
        subgraphs=subgraphs,
        blackboard_slices={
            str(k): tuple(str(t) for t in v)
            for k, v in dict(spec.get("blackboard_slices", {})).items()
        },
        allow_peer_candidate_read=(
            bool(spec["allow_peer_candidate_read"])
            if spec.get("allow_peer_candidate_read") is not None
            else None
        ),
    )


__all__ = [
    "ALL_TOPOLOGIES",
    "TASK_INFO_TOPICS",
    "V1_ACTIVE_TOPOLOGIES",
    "TopologyConfig",
    "TopologyDecision",
    "TopologyGraph",
    "TopologyKind",
    "TopologyOperation",
    "build_topology_graph",
    "normalize_topology_spec",
    "topology_config_from_spec",
]
