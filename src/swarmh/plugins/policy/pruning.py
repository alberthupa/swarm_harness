"""Layer 6 Early Pruning policy component (M14, ADR 0026).

Pure component (imports only `swarmh.core.domain`) evaluated inside `RuleTableControlPolicy`
(and therefore `HybridControlPolicy`) when `control_policy_config["early_pruning"]` is set.

Inspects `evaluation.checkpoint.completed` cost/score deltas against Layer 6 thresholds:
- `max_cost_without_verified_lift_usd`: triggers when cumulative cost >= threshold and
  checkpoint best score has not improved over prior checkpoints.
- `min_checkpoint_score_by_phase_2`: triggers when `len(phases) >= 2` and latest checkpoint
  best score < threshold.

On breach, emits pure `ProposedPrimitive` effects (`pairing.replace` when a fallback pairing
is configured, or `escalate` / `candidate.object` / `escalate`), never mutating state directly.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from swarmh.core.domain import (
    Event,
    PluginContext,
    Primitive,
    ProposedPrimitive,
    RunId,
)


@dataclass(frozen=True, slots=True)
class EarlyPruningConfig:
    """Validated Layer 6 early-pruning thresholds for one run."""

    max_cost_without_verified_lift_usd: float | None = None
    min_checkpoint_score_by_phase_2: float | None = None
    on_breach_action: str = "pairing.replace_or_escalate"

    @property
    def enabled(self) -> bool:
        return (
            self.max_cost_without_verified_lift_usd is not None
            or self.min_checkpoint_score_by_phase_2 is not None
        )

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> EarlyPruningConfig:
        if not isinstance(raw, Mapping):
            return cls()
        raw_mc = raw.get("max_cost_without_verified_lift_usd")
        raw_ms = raw.get("min_checkpoint_score_by_phase_2")
        mc = (
            float(raw_mc)
            if isinstance(raw_mc, (int, float))
            and not isinstance(raw_mc, bool)
            and float(raw_mc) > 0
            else None
        )
        ms = (
            float(raw_ms)
            if isinstance(raw_ms, (int, float))
            and not isinstance(raw_ms, bool)
            and 0.0 <= float(raw_ms) <= 1.0
            else None
        )
        action = str(raw.get("on_breach_action", "pairing.replace_or_escalate")).strip()
        if not action:
            action = "pairing.replace_or_escalate"
        return cls(
            max_cost_without_verified_lift_usd=mc,
            min_checkpoint_score_by_phase_2=ms,
            on_breach_action=action,
        )


def _checkpoint_best_score(event: Event) -> float | None:
    raw = event.payload.get("best_score")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    artifact = event.payload.get("artifact")
    if isinstance(artifact, Mapping):
        scores = artifact.get("scores")
        if isinstance(scores, Mapping):
            vals: list[float] = []
            for entry in scores.values():
                if isinstance(entry, Mapping):
                    c = entry.get("composite")
                    if isinstance(c, (int, float)) and not isinstance(c, bool):
                        vals.append(float(c))
                elif isinstance(entry, (int, float)) and not isinstance(entry, bool):
                    vals.append(float(entry))
            if vals:
                return max(vals)
    return None


def _run_cost_usd(state: Mapping[str, Any]) -> float:
    budget = state.get("budget")
    if not isinstance(budget, Mapping):
        return 0.0
    for key in ("total_cost_usd", "cost_usd"):
        raw = budget.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return float(raw)
    by_agent = budget.get("by_agent")
    if isinstance(by_agent, Mapping):
        total = 0.0
        for rec in by_agent.values():
            if isinstance(rec, Mapping):
                c = rec.get("cost_usd", 0.0)
                if isinstance(c, (int, float)) and not isinstance(c, bool):
                    total += float(c)
        return total
    return 0.0


def _first_replaceable_agent(
    state: Mapping[str, Any],
    fallbacks_by_agent: Mapping[str, Mapping[str, Any]],
) -> tuple[str, Mapping[str, Any]] | None:
    active = state.get("active_agents")
    active_set = {str(a) for a in active} if isinstance(active, (list, tuple)) else set()
    for agent_id in sorted(active_set):
        fb = fallbacks_by_agent.get(agent_id)
        if fb and fb.get("harness") and fb.get("model"):
            return agent_id, fb
    return None


class EarlyPruningPolicy:
    """Stateful-per-run Layer 6 checkpoint pruning evaluator (pure Effects only)."""

    def __init__(self) -> None:
        self._configs: dict[RunId, EarlyPruningConfig] = {}
        self._best_score_seen: dict[RunId, float] = {}
        self._cost_at_last_lift: dict[RunId, float] = {}
        self._fallbacks: dict[RunId, dict[str, dict[str, Any]]] = {}
        self._fired: dict[RunId, set[str]] = {}

    def activate(self, run_id: RunId, config: Mapping[str, Any]) -> None:
        raw_pruning = config.get("early_pruning")
        self._configs[run_id] = EarlyPruningConfig.from_mapping(
            raw_pruning if isinstance(raw_pruning, Mapping) else None
        )
        self._best_score_seen.pop(run_id, None)
        self._cost_at_last_lift[run_id] = 0.0
        self._fired[run_id] = set()
        fb_map: dict[str, dict[str, Any]] = {}
        raw_fbs = config.get("pruning_fallbacks")
        if isinstance(raw_fbs, Mapping):
            for aid, fb in raw_fbs.items():
                if isinstance(fb, Mapping):
                    fb_map[str(aid)] = dict(fb)
        self._fallbacks[run_id] = fb_map

    def deactivate(self, run_id: RunId) -> None:
        self._configs.pop(run_id, None)
        self._best_score_seen.pop(run_id, None)
        self._cost_at_last_lift.pop(run_id, None)
        self._fallbacks.pop(run_id, None)
        self._fired.pop(run_id, None)

    def on_event(self, ctx: PluginContext, event: Event) -> tuple[ProposedPrimitive, ...]:
        cfg = self._configs.get(ctx.run_id)
        if cfg is None or not cfg.enabled:
            return ()
        if event.type != "evaluation.checkpoint.completed":
            return ()

        score = _checkpoint_best_score(event)
        cost = _run_cost_usd(ctx.state)
        prev_best = self._best_score_seen.get(ctx.run_id)
        if score is not None and (prev_best is None or score > prev_best):
            self._best_score_seen[ctx.run_id] = score
            self._cost_at_last_lift[ctx.run_id] = cost
            lifted = True
        else:
            lifted = False

        fired = self._fired.setdefault(ctx.run_id, set())
        breach_reason: str | None = None
        breach_key: str | None = None

        # Check 1: cost burned without verified lift
        if (
            cfg.max_cost_without_verified_lift_usd is not None
            and not lifted
            and "cost_without_lift" not in fired
        ):
            cost_since_lift = cost - self._cost_at_last_lift.get(ctx.run_id, 0.0)
            if cost_since_lift >= cfg.max_cost_without_verified_lift_usd:
                breach_key = "cost_without_lift"
                breach_reason = (
                    f"Early pruning breach: burned ${cost_since_lift:.4f} without verified "
                    f"checkpoint lift (limit=${cfg.max_cost_without_verified_lift_usd:.4f})"
                )

        # Check 2: minimum score by phase 2
        if (
            breach_key is None
            and cfg.min_checkpoint_score_by_phase_2 is not None
            and "min_score_phase_2" not in fired
        ):
            phases = ctx.state.get("phases")
            phase_count = len(phases) if isinstance(phases, (list, tuple)) else 0
            best_now = self._best_score_seen.get(ctx.run_id, 0.0)
            if phase_count >= 2 and best_now < cfg.min_checkpoint_score_by_phase_2:
                breach_key = "min_score_phase_2"
                breach_reason = (
                    f"Early pruning breach: best checkpoint score {best_now:.3f} by phase "
                    f"{phase_count} is below floor {cfg.min_checkpoint_score_by_phase_2:.3f}"
                )

        if breach_key is None or breach_reason is None:
            return ()

        fired.add(breach_key)
        return self._propose_breach_action(ctx, event, cfg.on_breach_action, breach_reason)

    def _propose_breach_action(
        self,
        ctx: PluginContext,
        event: Event,
        action: str,
        reason: str,
    ) -> tuple[ProposedPrimitive, ...]:
        if action in {"pairing.replace_or_escalate", "pairing.replace"}:
            candidate = _first_replaceable_agent(ctx.state, self._fallbacks.get(ctx.run_id, {}))
            if candidate is not None:
                agent_id, fb = candidate
                params: dict[str, Any] = {
                    "agent_id": agent_id,
                    "harness": str(fb["harness"]),
                    "model": str(fb["model"]),
                    "reason": reason,
                }
                if fb.get("effort") is not None:
                    params["effort"] = str(fb["effort"])
                return (
                    ProposedPrimitive(
                        primitive=Primitive(name="pairing.replace", params=params),
                        justification=reason,
                        cause=event.event_id,
                    ),
                )
            if action == "pairing.replace":
                return ()
        return (
            ProposedPrimitive(
                primitive=Primitive(
                    name="escalate",
                    params={
                        "reason": reason,
                        "severity": "warning",
                        "context": {
                            "source": "early_pruning",
                            "on_breach_action": action,
                            "at_seq": event.seq,
                        },
                    },
                ),
                justification=reason,
                cause=event.event_id,
            ),
        )


__all__ = ["EarlyPruningConfig", "EarlyPruningPolicy"]
