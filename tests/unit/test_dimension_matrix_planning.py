"""Unit tests for all-dimensions planning, leader sync, compatibility matrix & rule_table."""

from __future__ import annotations

import pytest

from swarmh.sdk.run_config import (
    RunConfigError,
    config_propose_params,
    plan_start,
    resolve_start_config,
)


@pytest.mark.unit
def test_hierarchy_defaults_to_first_declared_agent_not_alphabetical() -> None:
    cfg = resolve_start_config(
        file_config={
            "topology": "hierarchy",
            "interaction": "delegation",
            "agents": [
                {"agent_id": "neon", "harness": "agy", "model": "neon"},
                {"agent_id": "kimi", "harness": "opencode", "model": "m1"},
                {"agent_id": "codex", "harness": "codex", "model": "gpt-6.2-sol"},
            ],
        }
    )
    assert cfg.lead == "neon"
    assert cfg.topology_config == {"parents": {"kimi": "neon", "codex": "neon"}}
    assert cfg.agents[0]["role"] == "lead"
    assert cfg.interaction_config == {"delegator": "neon"}
    assert cfg.decision == "delegated"
    assert cfg.decision_config == {"delegate": "neon", "accept_delegate_authored": True}
    assert not any(d["severity"] == "error" for d in cfg.diagnostics)


@pytest.mark.unit
def test_explicit_lead_override_reroots_hierarchy_and_syncs_prompts() -> None:
    plan = plan_start(
        run_id="run_h1",
        aim="analyze q1 outlook",
        working_dir="/work",
        config_text="""
topology: hierarchy
interaction: delegation
agents:
  - agent_id: neon
    harness: agy
    model: neon
  - agent_id: kimi
    harness: opencode
    model: m1
  - agent_id: codex
    harness: codex
    model: gpt-6.2-sol
""",
        overrides={"lead": "codex"},
    )
    assert plan["lead"] == "codex"
    cfg = plan["config"]
    assert cfg["topology_config"] == {"parents": {"neon": "codex", "kimi": "codex"}}
    assert cfg["interaction_config"] == {"delegator": "codex"}
    assert cfg["decision_config"] == {"delegate": "codex", "accept_delegate_authored": True}

    by_id = {a["agent_id"]: a for a in cfg["agents"]}
    assert by_id["codex"]["role"] == "lead"
    assert "orchestrator (root)" in by_id["codex"]["options"]["system_prompt"]
    assert "Direct reports: kimi, neon" in by_id["codex"]["options"]["system_prompt"]
    assert "Manager (parent): codex" in by_id["neon"]["options"]["system_prompt"]
    assert "Peers:" not in by_id["neon"]["options"]["system_prompt"]


@pytest.mark.unit
def test_multilevel_hierarchy_from_per_agent_parents_and_cycle_detection() -> None:
    cfg = resolve_start_config(
        file_config={
            "topology": "hierarchy",
            "interaction": "delegation",
            "agents": [
                {"agent_id": "ceo", "harness": "codex", "model": "m"},
                {"agent_id": "vp", "harness": "agy", "model": "m", "parent": "ceo"},
                {"agent_id": "dev", "harness": "opencode", "model": "m", "parent": "vp"},
            ],
        }
    )
    assert cfg.lead == "ceo"
    assert cfg.topology_config == {"parents": {"vp": "ceo", "dev": "vp"}}
    params = config_propose_params(cfg, run_id="r", statement="build", working_dir="/w")
    by_id = {a["agent_id"]: a for a in params["agents"]}
    assert "sub-lead" in by_id["vp"]["options"]["system_prompt"]
    assert "Manager: ceo" in by_id["vp"]["options"]["system_prompt"]
    assert "Direct reports: dev" in by_id["vp"]["options"]["system_prompt"]
    assert not any(d["severity"] == "error" for d in cfg.diagnostics)

    cyclic = resolve_start_config(
        file_config={
            "topology": "hierarchy",
            "agents": [
                {"agent_id": "a", "harness": "codex", "model": "m", "parent": "b"},
                {"agent_id": "b", "harness": "codex", "model": "m", "parent": "a"},
            ],
        }
    )
    codes = {d["code"]: d["severity"] for d in cyclic.diagnostics}
    assert codes["hierarchy_invalid_tree"] == "error"

    with pytest.raises(RunConfigError, match="lead/orchestrator"):
        resolve_start_config(cli_agents=["a:codex", "b:codex"], cli_lead="ghost")


@pytest.mark.unit
def test_linear_and_sparse_and_singleton_and_hybrid_validation() -> None:
    # Linear preserves declared order (z -> m -> a), not alphabetical.
    lin = resolve_start_config(
        cli_agents=["z:codex", "m:codex", "a:codex"],
        cli_topology="linear",
    )
    assert lin.topology_config == {"stages": [["z"], ["m"], ["a"]]}

    # Sparse defaults to directed ring with warning when edges omitted.
    sp = resolve_start_config(
        cli_agents=["a:codex", "b:codex", "c:codex"],
        cli_topology="sparse",
    )
    assert sp.topology_config == {"edges": [["a", "b"], ["b", "c"], ["c", "a"]]}
    assert any(
        d["code"] == "sparse_default_ring" and d["severity"] == "warning" for d in sp.diagnostics
    )

    # Singleton with >1 agent is a hard error.
    s_bad = resolve_start_config(cli_count=2, cli_topology="singleton")
    assert any(
        d["code"] == "singleton_agent_count" and d["severity"] == "error" for d in s_bad.diagnostics
    )

    # Hybrid without subgraphs is a hard error.
    h_bad = resolve_start_config(cli_count=2, cli_topology="hybrid")
    assert any(
        d["code"] == "hybrid_missing_subgraphs" and d["severity"] == "error"
        for d in h_bad.diagnostics
    )


@pytest.mark.unit
def test_compatibility_matrix_errors_and_warnings() -> None:
    # Evaluator-gated decisions without evaluators -> error.
    for dec in ("best_of_n", "truth_wins", "pareto", "satisficing"):
        cfg = resolve_start_config(cli_decision=dec)
        assert any(
            d["code"] == "evaluator_required_for_decision" and d["severity"] == "error"
            for d in cfg.diagnostics
        ), dec

    # Isolated + peer interaction -> error.
    iso = resolve_start_config(cli_topology="isolated", cli_interaction="delegation")
    assert any(
        d["code"] == "isolated_incompatible_interaction" and d["severity"] == "error"
        for d in iso.diagnostics
    )

    # Delegation + majority -> warning + automatic peer_review bridge rules.
    bridge = resolve_start_config(
        cli_agents=["lead:agy", "w1:codex", "w2:opencode"],
        cli_topology="hierarchy",
        cli_interaction="delegation",
        cli_decision="majority",
    )
    assert any(
        d["code"] == "delegation_with_vote_decision" and d["severity"] == "warning"
        for d in bridge.diagnostics
    )
    assert not any(d["severity"] == "error" for d in bridge.diagnostics)
    rule_names = [r["name"] for r in (bridge.control_policy_config or {})["rules"]]
    assert "delegation_to_lead_synthesis" in rule_names
    assert "synthesis_to_peer_review" in rule_names
    assert "peer_review_to_decision" in rule_names

    # agentic_subrun without explicit decision_config gets interactive 1-judge default.
    sub = resolve_start_config(
        cli_agents=["lead:agy", "w1:codex"],
        cli_topology="hierarchy",
        cli_interaction="delegation",
        cli_decision="agentic_subrun",
    )
    assert sub.decision_config == {"spawn_judges": True, "budget_slice": {"max_turns": 12}}


@pytest.mark.unit
@pytest.mark.parametrize(
    "interaction",
    [
        "independent_exploration",
        "deliberation",
        "peer_review",
        "delegation",
        "competition",
        "blackboard_collaboration",
        "negotiation",
        "adversarial_reasoning",
        "synthesis",
        "emergent",
    ],
)
def test_every_interaction_protocol_gets_rule_table_transitions(interaction: str) -> None:
    cfg = resolve_start_config(
        cli_agents=["a1:opencode", "a2:opencode"],
        cli_topology="blackboard" if interaction != "delegation" else "hierarchy",
        cli_interaction=interaction,
        cli_decision="delegated" if interaction == "delegation" else "majority",
    )
    assert cfg.control_policy_config is not None
    rules = cfg.control_policy_config["rules"]
    assert any(r["name"] == "accepted_decision_to_terminate" for r in rules)
    assert any(
        r["event_type"] == "phase.exit_condition_met"
        and r.get("when", {}).get("interaction_protocol") == interaction
        for r in rules
    ), f"No exit transition rule for interaction '{interaction}'"
