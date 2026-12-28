"""Pure, policy-owned recovery ladder for runtime health alerts (M6-T3, ADR 0011, arch §11.4).

The StalenessMonitor only reports `agent.health.changed`; this helper decides the response. Each
non-healthy alert for an agent advances one rung of that state's ladder; `healthy` resets it.
Rungs that do not apply (no configured replacement, roster at `min_agents`) are skipped.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from swarmh.core.domain import (
    Effects,
    Event,
    PluginContext,
    Primitive,
    ProposedPrimitive,
    RunId,
    resolve_revision_stances,
)

DEFAULT_LADDERS: Mapping[str, tuple[str, ...]] = {
    "stalled": ("nudge", "interrupt", "restart", "replace", "reduce", "escalate"),
    "unresponsive": ("restart", "replace", "reduce", "escalate"),
    "blocked": ("escalate",),
}
KNOWN_RUNGS: frozenset[str] = frozenset(
    {
        "nudge",
        "interrupt",
        "restart",
        "replace",
        "reduce",
        "escalate",
        "abort",
        "abort_if_unapproved",
        "none",
    }
)


@dataclass
class _RunRecovery:
    ladders: dict[str, tuple[str, ...]]
    replacements: dict[str, dict[str, Any]]
    min_agents: int
    nudge_prompt: str | None
    rung_by_agent: dict[str, int] = field(default_factory=dict)
    last_state_by_agent: dict[str, str] = field(default_factory=dict)
    exhausted: set[str] = field(default_factory=set)
    # Agents that left (abort_if_unapproved held because they had approved everything current):
    # re-checked on every new revision, like the prototype's per-tick `approval != current`.
    departed: dict[str, tuple[str, str]] = field(default_factory=dict)


def _parse_config(config: Mapping[str, Any]) -> _RunRecovery:
    raw = config.get("recovery")
    rec = raw if isinstance(raw, Mapping) else {}
    ladders = {k: tuple(v) for k, v in DEFAULT_LADDERS.items()}
    raw_ladders = rec.get("ladders")
    if isinstance(raw_ladders, Mapping):
        for state, rungs in raw_ladders.items():
            if isinstance(rungs, Sequence) and not isinstance(rungs, str):
                ladders[str(state)] = tuple(str(r) for r in rungs if str(r) in KNOWN_RUNGS)
    replacements: dict[str, dict[str, Any]] = {}
    raw_repl = rec.get("replacements")
    if isinstance(raw_repl, Mapping):
        for aid, spec in raw_repl.items():
            if isinstance(spec, Mapping) and spec.get("harness") and spec.get("model"):
                replacements[str(aid)] = dict(spec)
    return _RunRecovery(
        ladders=ladders,
        replacements=replacements,
        min_agents=max(1, int(rec.get("min_agents", 1))),
        nudge_prompt=str(rec["nudge_prompt"]) if rec.get("nudge_prompt") else None,
    )


def _approved_all_current(state: Mapping[str, Any], agent_id: str) -> bool:
    raw = state.get("candidates")
    cands = raw if isinstance(raw, Mapping) else {}
    if not cands:
        return False
    return all(
        agent_id in resolve_revision_stances(rec).approvers
        for rec in cands.values()
        if isinstance(rec, Mapping)
    )


class RecoveryLadder:
    """Per-run, per-agent rung state; pure apart from that bookkeeping."""

    def __init__(self) -> None:
        self._runs: dict[RunId, _RunRecovery] = {}

    def activate(self, run_id: RunId, config: Mapping[str, Any]) -> None:
        self._runs[run_id] = _parse_config(config)

    def deactivate(self, run_id: RunId) -> None:
        self._runs.pop(run_id, None)

    def rung_state(self, run_id: RunId) -> Mapping[str, int]:
        run = self._runs.get(run_id)
        return dict(run.rung_by_agent) if run is not None else {}

    def on_event(self, ctx: PluginContext, event: Event) -> Effects:
        if event.type == "candidate.published":
            return self._recheck_departed(ctx, event)
        if event.type != "agent.health.changed":
            return ()
        run = self._runs.get(ctx.run_id)
        if run is None:
            run = _parse_config({})
            self._runs[ctx.run_id] = run
        agent_id = str(event.payload["agent_id"])
        new_state = str(event.payload["new_state"])
        if new_state in {"healthy", "degraded"}:
            run.rung_by_agent.pop(agent_id, None)
            run.last_state_by_agent.pop(agent_id, None)
            run.exhausted.discard(agent_id)
            run.departed.pop(agent_id, None)
            return ()
        ladder = run.ladders.get(new_state, ())
        if run.last_state_by_agent.get(agent_id) != new_state:
            run.last_state_by_agent[agent_id] = new_state
            run.rung_by_agent[agent_id] = 0
            run.exhausted.discard(agent_id)
        idx = run.rung_by_agent.get(agent_id, 0)
        while idx < len(ladder):
            rung = ladder[idx]
            idx += 1
            proposals = self._rung(ctx, run, rung, agent_id, event)
            if proposals is None:
                continue  # rung not applicable; try the next one
            run.rung_by_agent[agent_id] = idx
            return proposals
        run.rung_by_agent[agent_id] = idx
        if agent_id in run.exhausted or not ladder:
            return ()
        run.exhausted.add(agent_id)
        decision_proto = str(ctx.state.get("decision_protocol") or "")
        decision_cfg = ctx.state.get("decision_config")
        delegate_id = (
            str(decision_cfg.get("delegate") or "").strip()
            if isinstance(decision_cfg, Mapping)
            else ""
        )
        if decision_proto == "delegated" and delegate_id == agent_id:
            payload: dict[str, Any] = {
                "reason": (
                    f"delegated decision lead '{agent_id}' is {new_state} and recovery "
                    "ladder exhausted; human intervention required"
                ),
                "severity": "critical",
                "options": [
                    f"restart delegate '{agent_id}'",
                    "switch decision protocol (e.g. majority or best_of_n)",
                    "approve a candidate manually and terminate",
                ],
            }
        else:
            payload = {
                "reason": f"recovery ladder exhausted for '{agent_id}' ({new_state})",
                "severity": "critical",
            }
        return (
            self._propose(
                "escalate",
                payload,
                event,
                "ladder exhausted",
            ),
        )

    def _recheck_departed(self, ctx: PluginContext, event: Event) -> Effects:
        run = self._runs.get(ctx.run_id)
        if run is None or not run.departed:
            return ()
        for agent_id in sorted(run.departed):
            if _approved_all_current(ctx.state, agent_id):
                continue
            health, reason = run.departed.pop(agent_id)
            return (
                self._propose(
                    "run.terminate",
                    {
                        "outcome": "aborted",
                        "reason": (
                            f"agent '{agent_id}' {health} ({reason}) before approving the "
                            f"current revision (revision published after it left)"
                        ),
                    },
                    event,
                    f"{agent_id} departed; new revision -> abort_if_unapproved",
                ),
            )
        return ()

    @staticmethod
    def _propose(name: str, params: Mapping[str, Any], event: Event, why: str) -> ProposedPrimitive:
        return ProposedPrimitive(
            primitive=Primitive(name=name, params=dict(params)),
            justification=f"recovery: {why}",
            cause=event.event_id,
        )

    def _rung(
        self,
        ctx: PluginContext,
        run: _RunRecovery,
        rung: str,
        agent_id: str,
        event: Event,
    ) -> tuple[ProposedPrimitive, ...] | None:
        state = ctx.state
        reason = str(event.payload.get("reason", ""))
        health = str(event.payload["new_state"])
        why = f"{agent_id} {health} ({reason}) -> {rung}"
        if rung == "none":
            return ()
        if rung in {"nudge", "interrupt"}:
            params: dict[str, Any] = {"agent_id": agent_id, "interrupt": rung == "interrupt"}
            if run.nudge_prompt is not None:
                params["prompt"] = run.nudge_prompt
            return (self._propose("agent.nudge", params, event, why),)
        if rung == "restart":
            return (
                self._propose(
                    "agent.restart",
                    {"agent_id": agent_id, "reason": f"recovery: {health}"},
                    event,
                    why,
                ),
            )
        if rung == "replace":
            spec = run.replacements.get(agent_id)
            if spec is None:
                return None
            repl: dict[str, Any] = {
                "agent_id": agent_id,
                "harness": str(spec["harness"]),
                "model": str(spec["model"]),
                "reason": f"recovery: {health}",
            }
            if isinstance(spec.get("options"), Mapping):
                repl["options"] = dict(spec["options"])
            return (self._propose("pairing.replace", repl, event, why),)
        if rung == "reduce":
            raw_active = state.get("active_agents", ())
            active = list(raw_active) if isinstance(raw_active, (list, tuple)) else []
            if len(active) <= run.min_agents or agent_id not in active:
                return None
            return (
                self._propose(
                    "agents.reduce",
                    {"agent_ids": [agent_id], "reason": f"recovery: {health}"},
                    event,
                    why,
                ),
            )
        if rung == "escalate":
            return (
                self._propose(
                    "escalate",
                    {
                        "reason": f"agent '{agent_id}' {health}: {reason}",
                        "severity": "critical" if health == "blocked" else "warning",
                    },
                    event,
                    why,
                ),
            )
        if rung in {"abort", "abort_if_unapproved"}:
            if rung == "abort_if_unapproved" and _approved_all_current(state, agent_id):
                run.departed[agent_id] = (health, reason)
                return ()
            return (
                self._propose(
                    "run.terminate",
                    {
                        "outcome": "aborted",
                        "reason": (
                            f"agent '{agent_id}' {health} ({reason}) before approving the "
                            "current revision"
                            if rung == "abort_if_unapproved"
                            else f"agent '{agent_id}' {health} ({reason})"
                        ),
                    },
                    event,
                    why,
                ),
            )
        return None


__all__ = ["DEFAULT_LADDERS", "KNOWN_RUNGS", "RecoveryLadder"]
