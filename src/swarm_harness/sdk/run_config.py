"""Run-start config (JSON & YAML) and agent-spec resolution shared by every client.

`swarm start` resolves it locally; swarmd serves the same resolution to the web cockpit as the
read-only `run.plan` method, so the browser launches a run with exactly the primitives and
parameters the CLI would send. Stdlib-only parsing (no `yaml` import, obeying the
`clients-hold-no-authoritative-state` architecture contract in `.importlinter`). Supports JSON
and standard block/flow YAML config documents (mappings, lists of scalars or objects, nested
mappings, comments, quoted strings, booleans, numbers).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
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
_MANUAL_POLICY_SENTINELS: frozenset[str] = frozenset({"none", "manual", "off", ""})
VALID_PERMISSION_PROFILES: frozenset[str] = frozenset(
    {"default", "read_only", "workspace_write", "auto_workspace", "full_access"}
)
_KNOWN_EFFORTS: frozenset[str] = frozenset(
    {"off", "minimal", "low", "medium", "high", "xhigh", "max"}
)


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
    """Resolved settings for `swarm start` after merging defaults, config file, and CLI flags."""

    agents: tuple[dict[str, Any], ...]
    topology: str
    interaction: str
    decision: str
    permission_profile: str
    objective: str | None = None
    control_policy: str | None = None
    control_policy_config: Mapping[str, Any] | None = None
    evaluators: tuple[dict[str, Any], ...] | None = None
    interaction_config: Mapping[str, Any] | None = None
    decision_config: Mapping[str, Any] | None = None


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
    cli_interaction: str | None = None,
    cli_decision: str | None = None,
    cli_control_policy: str | None = None,
    cli_permission_profile: str | None = None,
    cli_objective: str | None = None,
) -> StartConfig:
    """Resolve `swarm start` parameters from defaults -> config file -> CLI overrides."""
    cfg = dict(file_config or {})

    raw_count = cli_count if cli_count is not None else cfg.get("count")
    count: int | None = None
    if raw_count is not None:
        if isinstance(raw_count, bool) or not isinstance(raw_count, int) or raw_count < 1:
            raise RunConfigError(f"'count' must be an integer >= 1, got {raw_count!r}")
        count = raw_count

    harness = str(cli_harness or cfg.get("harness") or DEFAULT_HARNESS).strip()
    explicit_model = (
        str(cli_model).strip()
        if cli_model is not None
        else (str(cfg["model"]).strip() if cfg.get("model") is not None else None)
    )
    model = explicit_model if explicit_model else default_model_for_harness(harness)
    effort = (
        str(cli_effort).strip()
        if cli_effort is not None
        else (str(cfg["effort"]).strip() if cfg.get("effort") is not None else None)
    )

    permission_profile = str(
        cli_permission_profile or cfg.get("permission_profile") or DEFAULT_PERMISSION_PROFILE
    ).strip()
    if permission_profile not in VALID_PERMISSION_PROFILES:
        raise RunConfigError(
            f"invalid permission_profile '{permission_profile}' "
            f"(allowed: {sorted(VALID_PERMISSION_PROFILES)})"
        )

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
    for entry in agents:
        aid = str(entry["agent_id"])
        if aid in seen_ids:
            raise RunConfigError(f"duplicate agent_id '{aid}'")
        seen_ids.add(aid)

    topology = str(cli_topology or cfg.get("topology") or "mesh").strip()
    if topology == "star" and not any(a.get("role") == "hub" for a in agents):
        agents[0]["role"] = "hub"

    raw_evaluators = cfg.get("evaluators")
    evaluators: tuple[dict[str, Any], ...] | None = None
    if raw_evaluators is not None:
        if not isinstance(raw_evaluators, list):
            raise RunConfigError("config 'evaluators' must be a list of objects")
        parsed_evals: list[dict[str, Any]] = []
        for item in raw_evaluators:
            if not isinstance(item, Mapping):
                raise RunConfigError("each entry in config 'evaluators' must be an object")
            parsed_evals.append(dict(item))
        evaluators = tuple(parsed_evals)

    interaction = str(cli_interaction or cfg.get("interaction") or DEFAULT_INTERACTION).strip()
    default_decision = DEFAULT_EVALUATED_DECISION if evaluators else DEFAULT_DECISION
    decision = str(cli_decision or cfg.get("decision") or default_decision).strip()
    objective_raw = cli_objective if cli_objective is not None else cfg.get("objective")
    objective = str(objective_raw).strip() if objective_raw is not None else None

    if cli_control_policy is not None:
        raw_policy = str(cli_control_policy).strip()
        control_policy: str | None = (
            None if raw_policy.lower() in _MANUAL_POLICY_SENTINELS else raw_policy
        )
    elif "control_policy" in cfg:
        cfg_policy = cfg["control_policy"]
        if cfg_policy is None:
            control_policy = None
        else:
            raw_policy = str(cfg_policy).strip()
            control_policy = None if raw_policy.lower() in _MANUAL_POLICY_SENTINELS else raw_policy
    else:
        control_policy = DEFAULT_CONTROL_POLICY

    if isinstance(cfg.get("control_policy_config"), Mapping):
        control_policy_config: Mapping[str, Any] | None = dict(cfg["control_policy_config"])
    elif control_policy == "rule_table" and not evaluators:
        control_policy_config = {"rules": _default_no_eval_rules()}
    else:
        control_policy_config = None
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
    decision_config = (
        dict(cfg["decision_config"]) if isinstance(cfg.get("decision_config"), Mapping) else None
    )

    return StartConfig(
        agents=tuple(agents),
        topology=topology,
        interaction=interaction,
        decision=decision,
        permission_profile=permission_profile,
        objective=objective,
        control_policy=control_policy,
        control_policy_config=control_policy_config,
        evaluators=evaluators,
        interaction_config=interaction_config,
        decision_config=decision_config,
    )


# ---------------------------------------------------------------------------
# Launch plan: the primitives' parameters a client submits to start a run
# ---------------------------------------------------------------------------


def agent_system_prompt(
    run_id: str,
    agent_id: str,
    peer_ids: Sequence[str],
    working_dir: str | None,
) -> str:
    peers = ", ".join(p for p in peer_ids if p != agent_id) or "(none)"
    cwd_line = f"Working directory: {working_dir}\n" if working_dir else ""
    return (
        f"You are swarm agent '{agent_id}' in Swarm Harness run '{run_id}'.\n"
        f"{cwd_line}"
        f"Peers in this run: {peers}\n"
        "Your environment already provides SWARM_STATE_DIR, SWARM_AUTH_FILE, SWARM_RUN_ID, and "
        "SWARM_AGENT_ID, so `swarm` CLI commands automatically authenticate as your agent.\n"
        "IMPORTANT: Always execute `swarm ...` commands using your shell/bash tool — never just "
        "print a `swarm` or `candidate.*` command as plain chat text.\n"
        "Use `swarm` (via bash) to share progress, publish results, and review peers:\n"
        f"  swarm snapshot {run_id}\n"
        f'  swarm blackboard.post --run {run_id} --topic progress --body "..."\n'
        f"  swarm hypothesis.add --run {run_id} --hypothesis-id hyp-{agent_id}-1 "
        '--statement "..."\n'
        f"  swarm candidate.publish --run {run_id} --candidate-id cand-{agent_id}-1 "
        '--summary "..."\n'
        f"  swarm candidate.approve --run {run_id} --candidate-id <ID> --revision <REV>\n"
        f"  swarm candidate.object --run {run_id} --candidate-id <ID> --revision <REV> "
        '--reason "..."\n'
        f'  swarm message.send --run {run_id} --to broadcast --body "..."\n'
    )


def agent_task_prompt(run_id: str, agent_id: str, statement: str) -> str:
    return (
        f"Swarm run {run_id} (agent {agent_id}). Objective:\n\n"
        f"{statement}\n\n"
        "Start working on the objective now. When you form a concrete approach or result, "
        "execute via your shell/bash tool (do not just print as text): "
        f"`swarm hypothesis.add --run {run_id} ...` / `swarm candidate.publish --run {run_id} ...` "
        f"(or `swarm blackboard.post --run {run_id} ...`)."
    )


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
    for spec in agents:
        existing_opts = dict(spec["options"]) if isinstance(spec.get("options"), dict) else {}
        opts: dict[str, Any] = {
            "permission_profile": resolved.permission_profile,
            "system_prompt": agent_system_prompt(
                run_id, str(spec["agent_id"]), peer_ids, working_dir
            ),
            "task_prompt": agent_task_prompt(run_id, str(spec["agent_id"]), statement),
        }
        if working_dir:
            opts["cwd"] = str(working_dir)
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
    if resolved.interaction_config is not None:
        params["interaction_config"] = dict(resolved.interaction_config)
    if resolved.decision_config is not None:
        params["decision_config"] = dict(resolved.decision_config)
    return params


_OVERRIDE_KEYS: frozenset[str] = frozenset(
    {
        "count",
        "harness",
        "model",
        "effort",
        "agents",
        "topology",
        "interaction",
        "decision",
        "control_policy",
        "permission_profile",
        "objective",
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
) -> dict[str, Any]:
    """Resolve a launch exactly as `swarm start` does: defaults -> config document -> overrides.

    `config_text` is the content of a `swarm.yaml` / `swarm.json`; `overrides` carries the same
    names as the `swarm start` flags (`count`, `harness`, `model`, `effort`, `agents`,
    `topology`, `interaction`, `decision`, `control_policy`, `permission_profile`,
    `objective`). Pure: it reads and changes no run. The caller submits `objective.propose`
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

    resolved = resolve_start_config(
        file_config=file_cfg,
        cli_agents=spec_agents,
        cli_agents_json=agents_json,
        cli_count=count,
        cli_harness=_text(over.get("harness")),
        cli_model=_text(over.get("model")),
        cli_effort=_text(over.get("effort")),
        cli_topology=_text(over.get("topology")),
        cli_interaction=_text(over.get("interaction")),
        cli_decision=_text(over.get("decision")),
        cli_control_policy=_text(over.get("control_policy")),
        cli_permission_profile=_text(over.get("permission_profile")),
        cli_objective=_text(over.get("objective")),
    )
    statement = str(resolved.objective or aim or "").strip()
    cwd = _text(working_dir)
    return {
        "run_id": run_id,
        "statement": statement,
        "working_dir": cwd,
        "permission_profile": resolved.permission_profile,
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
    "DEFAULT_INTERACTION",
    "DEFAULT_OPENCODE_MODEL",
    "DEFAULT_PERMISSION_PROFILE",
    "VALID_PERMISSION_PROFILES",
    "RunConfigError",
    "StartConfig",
    "agent_system_prompt",
    "agent_task_prompt",
    "config_propose_params",
    "default_model_for_harness",
    "load_config_file",
    "parse_agent_spec",
    "parse_config_text",
    "plan_start",
    "resolve_start_config",
]
