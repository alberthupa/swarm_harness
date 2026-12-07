"""Pure, policy-owned fallback ladder for provider limits (M6-T4, ADR 0012, arch §11.1.1).

Each `limit.detected` advances the agent's rung for that limit kind. Progress by the agent resets
its rungs. Rungs the pairing's capability descriptor or the budget rule out are skipped. Backoff
retries are two-step: `agent.restart{delay_seconds}` schedules, and the `limit_retry` timer's
`deadline.reached` triggers the actual restart proposal from here.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from swarm_harness.core.domain import (
    Effects,
    Event,
    PluginContext,
    Primitive,
    ProposedPrimitive,
    RunId,
    pairing_key,
)

LIMIT_RETRY_TIMER_KIND = "limit_retry"

DEFAULT_LIMIT_LADDERS: Mapping[str, tuple[str, ...]] = {
    "transient_error": ("retry", "retry", "reroute", "escalate"),
    "rate_limit": ("retry", "reroute", "reduce", "escalate"),
    "quota_exhausted": ("reroute", "reduce", "escalate"),
    "context_window_exceeded": ("compact", "reroute", "escalate"),
    "model_unavailable": ("reroute", "escalate"),
}
KNOWN_LIMIT_RUNGS: frozenset[str] = frozenset(
    {"retry", "compact", "reroute", "reduce", "degrade", "escalate"}
)
_REDISPATCH_RUNGS: frozenset[str] = frozenset({"retry", "compact", "reroute"})
_CAPABILITY_FOR_RUNG: Mapping[str, str] = {"retry": "retry", "compact": "compact_context"}
AGENT_PROGRESS_EVENTS: frozenset[str] = frozenset(
    {
        "blackboard.posted",
        "candidate.published",
        "candidate.approved",
        "candidate.objected",
        "hypothesis.added",
        "message.sent",
    }
)


@dataclass
class _RunLimits:
    ladders: dict[str, tuple[str, ...]]
    alternates: dict[str, tuple[dict[str, Any], ...]]
    backoff_base_s: float
    backoff_max_s: float
    min_agents: int
    degrade_interaction: str | None
    rung: dict[tuple[str, str], int] = field(default_factory=dict)
    retries: dict[str, int] = field(default_factory=dict)
    used_alternates: dict[str, set[str]] = field(default_factory=dict)
    pending_retry: dict[str, str] = field(default_factory=dict)
    exhausted: set[tuple[str, str]] = field(default_factory=set)


def _parse(config: Mapping[str, Any]) -> _RunLimits:
    raw = config.get("limits")
    cfg = raw if isinstance(raw, Mapping) else {}
    ladders = {k: tuple(v) for k, v in DEFAULT_LIMIT_LADDERS.items()}
    raw_ladders = cfg.get("ladders")
    if isinstance(raw_ladders, Mapping):
        for kind, rungs in raw_ladders.items():
            if isinstance(rungs, Sequence) and not isinstance(rungs, str):
                ladders[str(kind)] = tuple(str(r) for r in rungs if str(r) in KNOWN_LIMIT_RUNGS)
    alternates: dict[str, tuple[dict[str, Any], ...]] = {}
    raw_alt = cfg.get("alternates")
    if isinstance(raw_alt, Mapping):
        for aid, items in raw_alt.items():
            if isinstance(items, Sequence) and not isinstance(items, str):
                alternates[str(aid)] = tuple(
                    dict(it)
                    for it in items
                    if isinstance(it, Mapping) and it.get("harness") and it.get("model")
                )
    degrade = cfg.get("degrade_interaction")
    return _RunLimits(
        ladders=ladders,
        alternates=alternates,
        backoff_base_s=float(cfg.get("backoff_base_seconds", 5.0)),
        backoff_max_s=float(cfg.get("backoff_max_seconds", 300.0)),
        min_agents=max(1, int(cfg.get("min_agents", 1))),
        degrade_interaction=str(degrade) if degrade else None,
    )


def budget_exhausted(state: Mapping[str, Any]) -> bool:
    raw = state.get("budget")
    b = raw if isinstance(raw, Mapping) else {}
    pairs = (
        ("max_tokens", "used_total_tokens"),
        ("max_cost_usd", "used_cost_usd"),
        ("max_turns", "used_turns"),
    )
    for max_key, used_key in pairs:
        cap = b.get(max_key)
        if cap is not None and float(b.get(used_key, 0) or 0) >= float(cap):
            return True
    return False


def _alt_key(alt: Mapping[str, Any]) -> str:
    return f"{alt['harness']}|{alt['model']}|{alt.get('effort') or ''}"


class LimitLadder:
    """Per-run, per-(agent, limit kind) rung state; pure apart from that bookkeeping."""

    def __init__(self) -> None:
        self._runs: dict[RunId, _RunLimits] = {}

    def activate(self, run_id: RunId, config: Mapping[str, Any]) -> None:
        self._runs[run_id] = _parse(config)

    def deactivate(self, run_id: RunId) -> None:
        self._runs.pop(run_id, None)

    def handles(self, event: Event) -> bool:
        """Events consumed exclusively by the ladder (the host policy ignores them)."""
        return event.type == "limit.detected" or (
            event.type == "deadline.reached" and event.payload.get("kind") == LIMIT_RETRY_TIMER_KIND
        )

    def on_event(self, ctx: PluginContext, event: Event) -> Effects:
        run = self._runs.get(ctx.run_id)
        if run is None:
            run = _parse({})
            self._runs[ctx.run_id] = run
        if event.type == "limit.detected":
            return self._on_limit(ctx, run, event)
        if event.type == "deadline.reached" and event.payload.get("kind") == LIMIT_RETRY_TIMER_KIND:
            agent_id = str(event.payload.get("target_id", ""))
            reason = run.pending_retry.pop(agent_id, None)
            if reason is None:
                return ()
            return (
                self._propose(
                    "agent.restart", {"agent_id": agent_id, "reason": reason}, event, "retry"
                ),
            )
        if event.type in AGENT_PROGRESS_EVENTS:
            agent_id = event.actor.id
            for key in [k for k in run.rung if k[0] == agent_id]:
                run.rung.pop(key, None)
                run.exhausted.discard(key)
            run.retries.pop(agent_id, None)
            return ()
        if event.type == "agent.killed":
            agent_id = str(event.payload.get("agent_id", ""))
            run.pending_retry.pop(agent_id, None)
        return ()

    @staticmethod
    def _propose(name: str, params: Mapping[str, Any], event: Event, why: str) -> ProposedPrimitive:
        return ProposedPrimitive(
            primitive=Primitive(name=name, params=dict(params)),
            justification=f"limit fallback: {why}",
            cause=event.event_id,
        )

    def _on_limit(self, ctx: PluginContext, run: _RunLimits, event: Event) -> Effects:
        agent_id = str(event.payload["agent_id"])
        kind = str(event.payload["limit_kind"])
        ladder = run.ladders.get(kind, ("escalate",))
        key = (agent_id, kind)
        idx = run.rung.get(key, 0)
        exhausted = budget_exhausted(ctx.state)
        skipped_for_budget = False
        while idx < len(ladder):
            rung = ladder[idx]
            idx += 1
            if exhausted and rung in _REDISPATCH_RUNGS:
                skipped_for_budget = True
                continue
            if not self._capable(ctx.state, agent_id, rung):
                continue
            if rung == "escalate":
                run.rung[key] = idx
                why = (
                    "budget exhausted; redispatch refused"
                    if skipped_for_budget
                    else "fallback ladder reached escalate"
                )
                return self._escalate(agent_id, kind, event, why)
            proposals = self._rung(ctx, run, rung, agent_id, kind, event)
            if proposals is None:
                continue
            run.rung[key] = idx
            return proposals
        run.rung[key] = idx
        if key in run.exhausted:
            return ()
        run.exhausted.add(key)
        why = "budget exhausted" if exhausted else "ladder exhausted"
        return self._escalate(agent_id, kind, event, why)

    @staticmethod
    def _capable(state: Mapping[str, Any], agent_id: str, rung: str) -> bool:
        needed = _CAPABILITY_FOR_RUNG.get(rung)
        if needed is None:
            return True
        roster = state.get("roster")
        rec = roster.get(agent_id) if isinstance(roster, Mapping) else None
        fallbacks = rec.get("limit_fallbacks") if isinstance(rec, Mapping) else None
        if fallbacks is None:
            return True  # no descriptor: do not rule anything out
        return needed in fallbacks

    def _escalate(self, agent_id: str, kind: str, event: Event, why: str) -> Effects:
        detail = str(event.payload.get("detail", ""))
        pairing = f"{event.payload.get('harness')}/{event.payload.get('model')}"
        return (
            self._propose(
                "escalate",
                {
                    "reason": f"limit.{kind} on {pairing} for '{agent_id}' ({detail}): {why}",
                    "severity": "critical",
                },
                event,
                f"{agent_id} {kind} -> escalate",
            ),
            self._propose(
                "run.pause",
                {"reason": f"limit.{kind} for '{agent_id}': {why}"},
                event,
                f"{agent_id} {kind} -> pause",
            ),
        )

    def _rung(
        self,
        ctx: PluginContext,
        run: _RunLimits,
        rung: str,
        agent_id: str,
        kind: str,
        event: Event,
    ) -> Effects | None:
        state = ctx.state
        reason = f"limit.{kind}"
        why = f"{agent_id} {kind} -> {rung}"
        if rung == "retry":
            n = run.retries.get(agent_id, 0)
            run.retries[agent_id] = n + 1
            hint = event.payload.get("retry_after_seconds")
            delay = (
                float(hint)
                if hint is not None
                else min(run.backoff_max_s, run.backoff_base_s * (2**n))
            )
            run.pending_retry[agent_id] = f"{reason}: retry {n + 1}"
            return (
                self._propose(
                    "agent.restart",
                    {"agent_id": agent_id, "reason": f"{reason}: backoff", "delay_seconds": delay},
                    event,
                    f"{why} in {delay:g}s",
                ),
            )
        if rung == "compact":
            return (
                self._propose(
                    "agent.restart",
                    {
                        "agent_id": agent_id,
                        "reason": f"{reason}: compact",
                        "continuation": continuation_prompt(state, agent_id, kind),
                    },
                    event,
                    why,
                ),
            )
        if rung == "reroute":
            alt = self._next_alternate(state, run, agent_id)
            if alt is None:
                return None
            run.used_alternates.setdefault(agent_id, set()).add(_alt_key(alt))
            params: dict[str, Any] = {
                "agent_id": agent_id,
                "harness": str(alt["harness"]),
                "model": str(alt["model"]),
                "reason": reason,
                "continuation": continuation_prompt(state, agent_id, kind),
            }
            if alt.get("effort"):
                params["effort"] = str(alt["effort"])
            if isinstance(alt.get("options"), Mapping):
                params["options"] = dict(alt["options"])
            return (
                self._propose(
                    "pairing.replace", params, event, f"{why} {alt['harness']}/{alt['model']}"
                ),
            )
        if rung == "reduce":
            raw_active = state.get("active_agents", ())
            active = list(raw_active) if isinstance(raw_active, (list, tuple)) else []
            if len(active) <= run.min_agents or agent_id not in active:
                return None
            return (
                self._propose(
                    "agents.reduce", {"agent_ids": [agent_id], "reason": reason}, event, why
                ),
            )
        if rung == "degrade":
            target = run.degrade_interaction
            if target is None or state.get("interaction_protocol") == target:
                return None
            return (self._propose("interaction.switch", {"protocol": target}, event, why),)
        return None

    @staticmethod
    def _next_alternate(
        state: Mapping[str, Any], run: _RunLimits, agent_id: str
    ) -> dict[str, Any] | None:
        roster = state.get("roster")
        rec = roster.get(agent_id) if isinstance(roster, Mapping) else None
        current = (
            (str(rec.get("harness")), str(rec.get("model"))) if isinstance(rec, Mapping) else None
        )
        cwd = rec.get("cwd") if isinstance(rec, Mapping) else None
        raw_health = state.get("pairing_health")
        verdicts = raw_health if isinstance(raw_health, Mapping) else {}
        used = run.used_alternates.get(agent_id, set())
        for alt in run.alternates.get(agent_id, ()):
            if _alt_key(alt) in used:
                continue
            if current is not None and (str(alt["harness"]), str(alt["model"])) == current:
                continue
            key = pairing_key(str(alt["harness"]), str(alt["model"]), cwd)
            if verdicts.get(key) == "unhealthy":
                continue
            return alt
        return None


def continuation_prompt(state: Mapping[str, Any], agent_id: str, kind: str) -> str:
    """Deterministic continuation brief from projected state (no transcript needed)."""
    lines = [
        f"Your previous session for agent '{agent_id}' stopped on a provider limit ({kind}).",
        "Continue the same task; do not restart from scratch. Current shared state:",
    ]
    raw = state.get("candidates")
    cands = raw if isinstance(raw, Mapping) else {}
    for cid in sorted(cands):
        rec = cands[cid]
        if not isinstance(rec, Mapping):
            continue
        rev = rec.get("current_revision")
        summary = rec.get("summary") or ""
        lines.append(f"- candidate '{cid}' at revision {rev}: {summary}".rstrip(": "))
        objections = rec.get("objections")
        if isinstance(objections, (list, tuple)):
            for obj in objections:
                if (
                    isinstance(obj, Mapping)
                    and obj.get("actor_id") == agent_id
                    and obj.get("revision") == rev
                ):
                    lines.append(f"  - your open objection: {obj.get('reason', '')}")
    if not cands:
        lines.append("- no candidates published yet")
    lines.append("Re-read the blackboard before acting.")
    return "\n".join(lines)


__all__ = [
    "AGENT_PROGRESS_EVENTS",
    "DEFAULT_LIMIT_LADDERS",
    "KNOWN_LIMIT_RUNGS",
    "LimitLadder",
    "budget_exhausted",
    "continuation_prompt",
]
