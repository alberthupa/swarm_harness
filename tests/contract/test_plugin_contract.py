"""Plugin conformance contract tests for topology and interaction plugins (M4-T5)."""

from __future__ import annotations

import pytest

from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    Event,
    EventId,
    PluginInterface,
    PluginKind,
    RunId,
)
from swarm_harness.plugins.decision import create_builtin_decision_plugins
from swarm_harness.plugins.diagnostic import create_builtin_diagnostic_plugins
from swarm_harness.plugins.interaction import (
    DeliberationPlugin,
    IndependentExplorationPlugin,
    PeerReviewPlugin,
)
from swarm_harness.plugins.policy import create_builtin_policy_plugins
from swarm_harness.plugins.topology import create_all_topology_plugins
from tests.contract.plugin_conformance import (
    assert_interaction_exit_condition,
    assert_plugin_conforms,
)


@pytest.mark.contract
@pytest.mark.parametrize("plugin", create_all_topology_plugins(), ids=lambda p: p.id)
def test_topology_plugins_pass_conformance_suite(plugin: PluginInterface) -> None:
    assert_plugin_conforms(plugin, expected_kind=PluginKind.TOPOLOGY)


@pytest.mark.contract
@pytest.mark.parametrize("plugin", create_builtin_decision_plugins(), ids=lambda p: p.id)
def test_decision_plugins_pass_conformance_suite(plugin: PluginInterface) -> None:
    assert_plugin_conforms(plugin, expected_kind=PluginKind.DECISION)


@pytest.mark.contract
@pytest.mark.parametrize("plugin", create_builtin_diagnostic_plugins(), ids=lambda p: p.id)
def test_diagnostic_plugins_pass_conformance_suite(plugin: PluginInterface) -> None:
    assert_plugin_conforms(plugin, expected_kind=PluginKind.DIAGNOSTIC)


@pytest.mark.contract
@pytest.mark.parametrize("plugin", create_builtin_policy_plugins(), ids=lambda p: p.id)
def test_policy_plugins_pass_conformance_suite(plugin: PluginInterface) -> None:
    assert_plugin_conforms(plugin, expected_kind=PluginKind.CONTROL_POLICY)


@pytest.mark.contract
def test_independent_exploration_plugin_conformance() -> None:
    plugin = IndependentExplorationPlugin()
    assert_plugin_conforms(
        plugin,
        expected_kind=PluginKind.INTERACTION,
        activation_config={"min_proposals": 2},
    )

    run_id = RunId("run_ie_conf")
    exit_emit = assert_interaction_exit_condition(
        plugin,
        activation_config={"min_proposals": 2, "require_hypothesis": True},
        initial_state={
            "aim": "Speed up parser",
            "active_agents": ["ada", "bo"],
            "candidates": {},
            "hypotheses": {},
        },
        trigger_state={
            "aim": "Speed up parser",
            "active_agents": ["ada", "bo"],
            "candidates": {
                "cand-a": {"candidate_id": "cand-a", "author_id": "ada", "current_revision": 1},
                "cand-b": {"candidate_id": "cand-b", "author_id": "bo", "current_revision": 1},
            },
            "hypotheses": {
                "H1": {"hypothesis_id": "H1", "status": "open", "author_id": "ada"},
                "H2": {"hypothesis_id": "H2", "status": "open", "author_id": "bo"},
            },
        },
        trigger_event=Event(
            event_id=EventId("ev_cand_b"),
            run_id=run_id,
            seq=10,
            type="candidate.published",
            timestamp="2026-12-06T18:00:00Z",
            actor=Actor(kind=ActorKind.SWARM_AGENT, id="bo"),
            payload={"candidate_id": "cand-b", "revision": 1, "summary": "Bo draft"},
        ),
    )
    assert exit_emit.payload["candidate_ids"] == ["cand-a", "cand-b"]


@pytest.mark.contract
def test_deliberation_plugin_conformance() -> None:
    plugin = DeliberationPlugin()
    assert_plugin_conforms(
        plugin,
        expected_kind=PluginKind.INTERACTION,
        activation_config={"min_critiques_per_candidate": 1, "require_synthesis": True},
    )

    run_id = RunId("run_delib_conf")
    base_candidates = {
        "cand-a": {
            "candidate_id": "cand-a",
            "author_id": "ada",
            "current_revision": 1,
            "objections": [],
            "approvals": {},
        },
        "cand-b": {
            "candidate_id": "cand-b",
            "author_id": "bo",
            "current_revision": 1,
            "objections": [],
            "approvals": {},
        },
    }
    exit_emit = assert_interaction_exit_condition(
        plugin,
        activation_config={"min_critiques_per_candidate": 1, "require_synthesis": True},
        initial_state={
            "active_agents": ["ada", "bo"],
            "candidates": base_candidates,
            "posts": [],
        },
        trigger_state={
            "active_agents": ["ada", "bo"],
            "candidates": base_candidates,
            "posts": [
                {
                    "topic": "critique",
                    "author_id": "bo",
                    "body": "Critique of cand-a",
                    "tags": ["cand-a"],
                },
                {
                    "topic": "critique",
                    "author_id": "ada",
                    "body": "Critique of cand-b",
                    "tags": ["cand-b"],
                },
                {
                    "topic": "synthesis",
                    "author_id": "ada",
                    "body": "Combine cand-a buffer with cand-b parser",
                    "tags": [],
                },
            ],
        },
        trigger_event=Event(
            event_id=EventId("ev_synth"),
            run_id=run_id,
            seq=12,
            type="blackboard.posted",
            timestamp="2026-12-06T18:00:00Z",
            actor=Actor(kind=ActorKind.SWARM_AGENT, id="ada"),
            payload={"post_id": "p3", "topic": "synthesis", "body": "Combine"},
        ),
    )
    assert exit_emit.payload["reason"] == "all_proposals_critiqued_and_synthesized"


@pytest.mark.contract
def test_peer_review_plugin_conformance() -> None:
    plugin = PeerReviewPlugin()
    assert_plugin_conforms(
        plugin,
        expected_kind=PluginKind.INTERACTION,
        activation_config={"quorum": 2},
    )

    run_id = RunId("run_pr_conf")
    exit_emit = assert_interaction_exit_condition(
        plugin,
        activation_config={"quorum": 2, "require_zero_unresolved_objections": True},
        initial_state={
            "active_agents": ["ada", "bo", "cy"],
            "candidates": {
                "cand-a": {
                    "candidate_id": "cand-a",
                    "author_id": "ada",
                    "current_revision": 2,
                    "objections": [{"actor_id": "bo", "revision": 1, "reason": "fixed in rev 2"}],
                    "approvals": {},
                }
            },
        },
        trigger_state={
            "active_agents": ["ada", "bo", "cy"],
            "candidates": {
                "cand-a": {
                    "candidate_id": "cand-a",
                    "author_id": "ada",
                    "current_revision": 2,
                    "objections": [{"actor_id": "bo", "revision": 1, "reason": "fixed in rev 2"}],
                    "approvals": {
                        "bo": {"revision": 2},
                        "cy": {"revision": 2},
                    },
                }
            },
        },
        trigger_event=Event(
            event_id=EventId("ev_app_cy"),
            run_id=run_id,
            seq=15,
            type="candidate.approved",
            timestamp="2026-12-06T18:00:00Z",
            actor=Actor(kind=ActorKind.SWARM_AGENT, id="cy"),
            payload={"candidate_id": "cand-a", "revision": 2},
        ),
    )
    assert exit_emit.payload["candidate_id"] == "cand-a"
    assert exit_emit.payload["revision"] == 2
    assert exit_emit.payload["approvers"] == ["bo", "cy"]
