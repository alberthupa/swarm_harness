"""Unit tests for `swarm start` JSON/YAML run-config loader and agent resolution."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from swarm_harness.clients.cli.config import (
    DEFAULT_AGENT_COUNT,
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
    assert len(cfg.agents) == 3
    assert [a["agent_id"] for a in cfg.agents] == ["opencode-1", "opencode-2", "opencode-3"]
    assert all(a["harness"] == "opencode" for a in cfg.agents)
    assert all(a["model"] == DEFAULT_OPENCODE_MODEL for a in cfg.agents)
    assert cfg.topology == "mesh"
    assert cfg.interaction == "independent_exploration"
    assert cfg.decision == "best_of_n"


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

    from swarm_harness.clients.cli.config import parse_config_text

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
