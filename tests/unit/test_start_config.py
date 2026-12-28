"""Unit tests for `swarmh start` JSON/YAML run-config loader and agent resolution."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from swarmh.clients.cli.config import (
    DEFAULT_AGENT_COUNT,
    DEFAULT_CONTROL_POLICY,
    DEFAULT_DECISION,
    DEFAULT_EVALUATED_DECISION,
    DEFAULT_HARNESS,
    DEFAULT_OPENCODE_MODEL,
    RunConfigError,
    load_config_file,
    parse_agent_spec,
    resolve_start_config,
)


@pytest.mark.unit
def test_default_start_config_is_three_opencode_deepseek_agents() -> None:
    cfg = resolve_start_config()
    assert DEFAULT_AGENT_COUNT == 3
    assert DEFAULT_HARNESS == "opencode"
    assert DEFAULT_CONTROL_POLICY == "rule_table"
    assert DEFAULT_DECISION == "majority"
    assert DEFAULT_EVALUATED_DECISION == "best_of_n"
    assert len(cfg.agents) == 3
    assert [a["agent_id"] for a in cfg.agents] == ["opencode-1", "opencode-2", "opencode-3"]
    assert all(a["harness"] == "opencode" for a in cfg.agents)
    assert all(a["model"] == DEFAULT_OPENCODE_MODEL for a in cfg.agents)
    assert cfg.topology == "mesh"
    assert cfg.interaction == "independent_exploration"
    assert cfg.interaction_config == {"require_hypothesis": False}
    assert cfg.decision == "majority"
    assert cfg.control_policy == "rule_table"
    assert cfg.control_policy_config is not None
    rule_names = [r["name"] for r in cfg.control_policy_config["rules"]]
    assert "explore_to_peer_review" in rule_names
    assert "peer_review_to_decision" in rule_names
    assert "decision_failed_to_synthesis" in rule_names
    assert "synthesis_to_peer_review" in rule_names
    assert "decision_failed_to_escalate" in rule_names
    assert "accepted_decision_to_terminate" in rule_names
    pr_rule = next(
        r for r in cfg.control_policy_config["rules"] if r["name"] == "peer_review_to_decision"
    )
    assert pr_rule["once"] is False

    pr = resolve_start_config(cli_interaction="peer_review")
    assert pr.interaction_config is None


@pytest.mark.unit
def test_control_policy_opt_out_and_evaluator_aware_defaults() -> None:
    manual_cli = resolve_start_config(cli_control_policy="none")
    assert manual_cli.control_policy is None
    assert manual_cli.control_policy_config is None

    manual_yaml = resolve_start_config(file_config={"control_policy": None})
    assert manual_yaml.control_policy is None
    assert manual_yaml.control_policy_config is None

    with_evals = resolve_start_config(
        file_config={"evaluators": [{"evaluator_id": "eval:document", "category": "artifact"}]}
    )
    assert with_evals.control_policy == "rule_table"
    assert with_evals.decision == "best_of_n"
    # With evaluators present, rule_table uses its built-in DEFAULT_ADAPTIVE_RULES.
    assert with_evals.control_policy_config is None


@pytest.mark.unit
def test_count_harness_model_and_colon_model_agent_specs() -> None:
    cfg = resolve_start_config(cli_count=2, cli_harness="codex", cli_model="o3", cli_effort="high")
    assert [a["agent_id"] for a in cfg.agents] == ["codex-1", "codex-2"]
    assert all(
        a["harness"] == "codex" and a["model"] == "o3" and a["effort"] == "high" for a in cfg.agents
    )

    # Model containing a colon (e.g. `:tee` suffix) without an effort tier stays intact.
    spec = parse_agent_spec("ev:opencode:openrouter/~deepseek/deepseek-flash-latest:tee", {})
    assert spec == {
        "agent_id": "ev",
        "harness": "opencode",
        "model": "openrouter/~deepseek/deepseek-flash-latest:tee",
    }

    # Model containing a colon followed by a known effort tier splits cleanly.
    spec2 = parse_agent_spec("bo:codex:gpt-6.2-sol:high", {})
    assert spec2 == {
        "agent_id": "bo",
        "harness": "codex",
        "model": "gpt-6.2-sol",
        "effort": "high",
    }

    # Single --agent with --count N replicates cleanly.
    rep = resolve_start_config(cli_agents=["claude"], cli_count=4)
    assert [a["agent_id"] for a in rep.agents] == ["claude-1", "claude-2", "claude-3", "claude-4"]


@pytest.mark.unit
def test_yaml_and_json_config_files_and_cli_overrides(tmp_path: Path) -> None:
    yaml_path = tmp_path / "swarm.yaml"
    yaml_path.write_text(
        """# Heterogeneous swarm config
topology: mesh
interaction: independent_exploration
decision: best_of_n
permission_profile: full_access
interaction_config:
  min_proposals: 2
  require_hypothesis: true
agents:
  - agent_id: ds-1
    harness: opencode
    model: openrouter/~deepseek/deepseek-flash-latest
  - agent_id: bo
    harness: codex
    model: gpt-6.2-sol
    effort: low
  - harness: claude
    model: claude-sonnet-4-6
    permission_profile: auto_workspace
""",
        encoding="utf-8",
    )
    loaded_yaml = load_config_file(yaml_path)
    cfg = resolve_start_config(file_config=loaded_yaml, cli_topology="star")
    assert cfg.topology == "star"
    assert cfg.permission_profile == "full_access"
    assert cfg.interaction_config == {"min_proposals": 2, "require_hypothesis": True}
    assert [a["agent_id"] for a in cfg.agents] == ["ds-1", "bo", "claude-1"]
    assert cfg.agents[0]["role"] == "hub"
    assert cfg.agents[1]["effort"] == "low"
    assert cfg.agents[2]["options"] == {"permission_profile": "auto_workspace"}

    json_path = tmp_path / "swarm.json"
    json_path.write_text(
        json.dumps(
            {
                "count": 2,
                "harness": "opencode",
                "model": "openrouter/~deepseek/deepseek-pro-latest",
                "topology": "mesh",
            }
        ),
        encoding="utf-8",
    )
    cfg_json = resolve_start_config(file_config=load_config_file(json_path))
    assert len(cfg_json.agents) == 2
    assert all(a["model"] == "openrouter/~deepseek/deepseek-pro-latest" for a in cfg_json.agents)


@pytest.mark.unit
def test_agents_json_and_error_cases() -> None:
    cfg = resolve_start_config(
        cli_agents_json=json.dumps(
            [
                {"harness": "opencode", "model": "openrouter/~deepseek/deepseek-flash-latest"},
                {"agent_id": "custom", "harness": "pi", "effort": "high"},
            ]
        )
    )
    assert [a["agent_id"] for a in cfg.agents] == ["opencode-1", "custom"]
    assert cfg.agents[1]["model"] == "default"

    with pytest.raises(RunConfigError, match="count"):
        resolve_start_config(cli_count=0)
    with pytest.raises(RunConfigError, match="conflicts"):
        resolve_start_config(cli_agents=["codex", "claude"], cli_count=3)
    with pytest.raises(RunConfigError, match="duplicate"):
        resolve_start_config(cli_agents=["a1:codex", "a1:claude"])


@pytest.mark.unit
def test_termination_guide_config_examples_all_parse_and_resolve() -> None:
    import re

    from swarmh.clients.cli.config import parse_config_text

    guide = Path(__file__).resolve().parents[2] / "docs" / "guides" / "termination.md"
    text = guide.read_text(encoding="utf-8")
    blocks = re.findall(r"```(yaml|json)\n(.*?)```", text, flags=re.S)
    assert len(blocks) >= 4
    policies_seen: set[str | None] = set()
    for lang, body in blocks:
        raw = parse_config_text(body, suffix=f".{lang}")
        resolved = resolve_start_config(file_config=raw)
        assert resolved.agents
        policies_seen.add(resolved.control_policy)
    assert {"rule_table", "static", "hybrid"} <= policies_seen


@pytest.mark.unit
def test_plan_start_resolves_a_config_document_and_overrides_like_swarm_start() -> None:
    from swarmh.sdk.run_config import plan_start

    plan = plan_start(run_id="run_x", aim="solve it", working_dir="/work")
    cfg = plan["config"]
    assert plan["statement"] == "solve it"
    assert [a["agent_id"] for a in cfg["agents"]] == ["opencode-1", "opencode-2", "opencode-3"]
    assert (cfg["topology"], cfg["interaction"], cfg["decision"]) == (
        "mesh",
        "independent_exploration",
        "majority",
    )
    assert cfg["control_policy"] == "rule_table" and cfg["control_policy_config"]["rules"]
    opts = cfg["agents"][0]["options"]
    assert opts["cwd"] == "/work" and opts["permission_profile"] == "auto_workspace"
    assert "run_x" in opts["system_prompt"] and "solve it" in opts["task_prompt"]

    yaml_doc = "count: 2\nharness: codex\ndecision: best_of_n\ncontrol_policy: static\n"
    plan = plan_start(
        run_id="run_y",
        aim="a",
        config_text=yaml_doc,
        overrides={"count": 4, "topology": "star", "control_policy": "none", "model": ""},
    )
    cfg = plan["config"]
    assert [a["harness"] for a in cfg["agents"]] == ["codex"] * 4  # the override wins
    assert cfg["topology"] == "star" and cfg["agents"][0]["role"] == "hub"
    assert cfg["decision"] == "best_of_n" and "control_policy" not in cfg  # manual control

    plan = plan_start(
        run_id="run_z",
        overrides={
            "objective": "other aim",
            "agents": [{"agent_id": "a", "harness": "claude", "model": "m", "effort": "low"}],
        },
    )
    assert plan["statement"] == "other aim"
    assert plan["config"]["agents"][0]["effort"] == "low"
    assert (
        plan_start(run_id="r", overrides={"agents": ["x:codex"]})["config"]["agents"][0]["agent_id"]
        == "x"
    )

    with pytest.raises(RunConfigError, match="unknown override"):
        plan_start(run_id="r", overrides={"colour": "red"})
    with pytest.raises(RunConfigError):
        plan_start(run_id="r", config_text="{not json")


@pytest.mark.unit
def test_agent_prompts_and_interaction_directives_include_runnable_swarm_bash_commands() -> None:
    from swarmh.core.domain import AgentDirective, RunId
    from swarmh.core.kernel import ManualClock, ReadOnlyPluginContext
    from swarmh.plugins.interaction.argumentation import SynthesisPlugin
    from swarmh.plugins.interaction.independent_exploration import (
        IndependentExplorationPlugin,
    )
    from swarmh.plugins.interaction.peer_review import PeerReviewPlugin
    from swarmh.sdk.run_config import agent_system_prompt, agent_task_prompt

    sys_p = agent_system_prompt("run_abc", "nemotron", ["ds", "nemotron"], "/work")
    task_p = agent_task_prompt("run_abc", "nemotron", "solve")
    assert "shell/bash" in sys_p and "swarmh candidate.approve --run run_abc" in sys_p
    assert "shell/bash" in task_p and "swarmh candidate.publish --run run_abc" in task_p

    ctx = ReadOnlyPluginContext(
        run_id=RunId("run_abc"),
        phase_id=None,
        clock=ManualClock(),
        state={"aim": "solve", "active_agents": ["nemotron"], "candidates": {"c1": {}}},
    )
    ie = IndependentExplorationPlugin().on_activate(ctx, {})
    pr = PeerReviewPlugin().on_activate(ctx, {})
    sy = SynthesisPlugin().on_activate(ctx, {})
    for effects, expected_snippet in (
        (ie, "swarmh candidate.publish --run run_abc"),
        (pr, "swarmh candidate.approve --run run_abc"),
        (sy, "swarmh candidate.publish --run run_abc"),
    ):
        assert len(effects) == 1 and isinstance(effects[0], AgentDirective)
        assert "shell/bash" in effects[0].text
        assert expected_snippet in effects[0].text
    assert isinstance(sy[0], AgentDirective)
    assert "--parent-candidate-ids" in sy[0].text


@pytest.mark.unit
def test_bypass_permissions_overrides_each_profile_for_a_mixed_roster() -> None:
    from swarmh.sdk.run_config import plan_start

    roster = [
        {"harness": h, "options": {"permission_profile": "read_only"}}
        for h in ("codex", "claude", "agy", "opencode", "pi")
    ]
    config = json.dumps({"agents": roster})
    for enabled in (False, True):
        plan = plan_start(run_id="r", config_text=config, overrides={"bypass_permissions": enabled})
        assert [a["options"]["permission_profile"] for a in plan["config"]["agents"]] == [
            "full_access" if enabled else "read_only"
        ] * len(roster)


@pytest.mark.unit
def test_consensus_alias_resolves_to_unanimity_and_adversarial_loops_back_to_consensus() -> None:
    from swarmh.sdk.run_config import plan_start

    plan = plan_start(
        run_id="run_adv",
        overrides={
            "interaction": "adversarial_reasoning",
            "decision": "consensus",
            "agents": ["neon:agy", "astra:codex"],
        },
    )
    assert plan["config"]["decision"] == "unanimity"
    rules = plan["config"]["control_policy_config"]["rules"]
    by_name = {r["name"]: r for r in rules}
    assert "decision_failed_to_synthesis" in by_name
    assert by_name["decision_failed_to_synthesis"]["when"]["phase_count_lte"] == 2
    assert "synthesis_to_peer_review" in by_name
    assert by_name["decision_failed_to_escalate"]["when"]["phase_count_gte"] == 3


@pytest.mark.unit
def test_plan_start_accepts_verifier_and_checkpoint_trigger_overrides() -> None:
    from swarmh.sdk.run_config import plan_start

    profile = {
        "schema_version": 1,
        "id": "script_check",
        "version": 1,
        "artifact_checks": [
            {"id": "score", "kind": "script.run", "command": ["python", "eval/score.py"]}
        ],
    }
    cp_plan = plan_start(
        run_id="r_cp",
        aim="Climb leaderboard",
        overrides={
            "evaluators": [
                {
                    "evaluator_id": "eval:deterministic",
                    "usage": "checkpoints_only",
                    "profile": profile,
                }
            ],
            "checkpoint_triggers": {"enabled": True, "debounce_seconds": 10.0},
        },
    )
    cfg = cp_plan["config"]
    assert cfg["decision"] == "majority"
    assert cfg["evaluators"][0]["usage"] == "checkpoints_only"
    assert cfg["control_policy_config"]["checkpoint_triggers"]["enabled"] is True

    gate_plan = plan_start(
        run_id="r_gate",
        aim="Verified delivery",
        overrides={
            "decision": "truth_wins",
            "evaluators": [
                {
                    "evaluator_id": "eval:deterministic",
                    "usage": "both",
                    "profile": profile,
                }
            ],
        },
    )
    assert gate_plan["config"]["decision"] == "truth_wins"
    assert gate_plan["config"]["evaluators"][0]["usage"] == "both"
    assert gate_plan["diagnostics"] == []

    with pytest.raises(RunConfigError, match="must be a boolean"):
        plan_start(run_id="r", overrides={"bypass_permissions": "false"})
