"""Unit tests for primitive registry loading, catalogue completeness, and schema round-trip."""

from __future__ import annotations

import json

import pytest

from swarmh.core.domain import (
    ALL_PRIMITIVE_NAMES,
    INTERNAL_PRIMITIVE_NAMES,
    PRIMITIVE_PARAM_TYPES,
    ActorKind,
    PrimitiveName,
    PrimitiveSpec,
    UnknownPrimitiveError,
)
from swarmh.core.kernel.registry import PrimitiveRegistry, load_primitive_registry

# Exhaustive catalogue from arch_summary.md §8.3
ARCH_8_3_CATALOGUE: frozenset[str] = frozenset(
    {
        # Run
        "run.create",
        "run.pause",
        "run.resume",
        "run.terminate",
        "run.fork",
        "run.status",
        # Objective
        "objective.propose",
        "objective.amend",
        "objective.approve",
        "objective.show",
        # Config
        "config.propose",
        "config.amend",
        "config.approve",
        "config.show",
        # Agents
        "agent.spawn",
        "agent.kill",
        "agent.restart",
        "agents.expand",
        "agents.reduce",
        "agent.send",
        "pairing.replace",
        # Health
        "health.check",
        "health.status",
        "health.probe",
        "agent.nudge",
        # Topology
        "topology.reconfigure",
        "topology.show",
        # Interaction
        "interaction.switch",
        "interaction.show",
        # Decision
        "decision.switch",
        "decision.request",
        "decision.result",
        # Evaluation
        "evaluation.request",
        "evaluation.checkpoint",
        "evaluation.show",
        "evaluation.configure",
        # Shared state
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
        # Workspace (workspace.init / workspace.bundle added in M7, ADR 0015)
        "workspace.init",
        "workspace.bundle",
        "workspace.isolate",
        "workspace.share",
        "workspace.merge",
        "workspace.promote",
        # Git trees
        "tree.create",
        "tree.checkout",
        "tree.branch",
        "tree.commit",
        "tree.merge",
        "tree.diff",
        "tree.promote",
        "tree.list",
        # Human
        "escalate",
        "approval.grant",
        "approval.deny",
        "approval.configure",  # M8-T5 (ADR 0016)
        "lock.set",
        "lock.clear",
        # Budget
        "budget.set",
        "budget.show",
        # Internal service-principal primitives
        "observe_session",
        "agent.heartbeat",
        "agent.health.changed",
        "agent.usage",
        "limit.detected",
        "evaluation.completed",
        "health.checked",
        "run.recovered",
        "run.abandon",
        "tree.recorded",
        "approval.expire",  # M8-T5 (ADR 0016)
        "subrun.report",  # M9-T3 (ADR 0018)
        "deadline.reached",
    }
)


def test_registry_loads_all_arch_8_3_primitives_with_schemas() -> None:
    registry = load_primitive_registry()
    assert len(registry) == len(ARCH_8_3_CATALOGUE)
    assert registry.names() == ARCH_8_3_CATALOGUE

    for name in ARCH_8_3_CATALOGUE:
        spec = registry.require(name)
        assert isinstance(spec, PrimitiveSpec)
        assert spec.name == name
        assert spec.description != ""
        for actor_kind in ActorKind:
            assert actor_kind in spec.default_permissions


def test_registry_schema_round_trip() -> None:
    registry = load_primitive_registry()
    exported = registry.export_schema()
    encoded = json.dumps(exported, sort_keys=True)
    decoded = json.loads(encoded)
    rebuilt = PrimitiveRegistry.from_schema_dict(decoded)

    assert rebuilt.version == registry.version
    assert rebuilt.names() == registry.names()
    for name in registry.names():
        assert rebuilt.require(name) == registry.require(name)


def test_generated_python_types_match_registry() -> None:
    registry = load_primitive_registry()
    assert registry.names() == ALL_PRIMITIVE_NAMES
    assert registry.internal_primitives() == INTERNAL_PRIMITIVE_NAMES
    assert frozenset(m.value for m in PrimitiveName) == registry.names()
    assert frozenset(PRIMITIVE_PARAM_TYPES.keys()) == registry.names()


def test_registry_require_unknown_raises_typed_error() -> None:
    registry = load_primitive_registry()
    with pytest.raises(UnknownPrimitiveError, match=r"does\.not\.exist"):
        registry.require("does.not.exist")
