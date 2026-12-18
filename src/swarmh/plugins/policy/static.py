"""Pure static phase-script control policy plugin (M5-T3, arch_summary.md §9, §11.3)."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from swarmh.core.domain import (
    Done,
    Effects,
    Event,
    PluginContext,
    PluginKind,
    Primitive,
    ProposedPrimitive,
    RunId,
)
from swarmh.plugins.policy.limits import LimitLadder
from swarmh.plugins.policy.recovery import RecoveryLadder


@dataclass(slots=True)
class _ScriptProgress:
    phases: tuple[dict[str, Any], ...]
    current_index: int = 0
    eval_requested_for_step: bool = False
    decision_requested_for_step: bool = False
    terminated: bool = False


class StaticPhaseScriptPolicy:
    """Replays a fixed sequence of phases via ProposedPrimitive effects only (arch §9)."""

    @property
    def id(self) -> str:
        return "static"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def kind(self) -> PluginKind:
        return PluginKind.CONTROL_POLICY

    @property
    def config_schema(self) -> Mapping[str, Any]:
        return {
            "type": "object",
            "properties": {
                "phases": {"type": "array"},
                "recovery": {"type": "object"},
                "limits": {"type": "object"},
            },
        }

    def __init__(self) -> None:
        self._progress: dict[RunId, _ScriptProgress] = {}
        self._recovery = RecoveryLadder()
        self._limits = LimitLadder()

    @property
    def recovery(self) -> RecoveryLadder:
        return self._recovery

    @property
    def limits(self) -> LimitLadder:
        return self._limits

    def on_activate(self, ctx: PluginContext, config: Mapping[str, Any]) -> Effects:
        self._recovery.activate(ctx.run_id, config)
        self._limits.activate(ctx.run_id, config)
        raw_phases = config.get("phases", ())
        phases = (
            tuple(copy.deepcopy(dict(p)) for p in raw_phases if isinstance(p, Mapping))
            if isinstance(raw_phases, (list, tuple))
            else ()
        )
        self._progress[ctx.run_id] = _ScriptProgress(phases=phases)
        return ()

    def _propose_phase_switch(
        self,
        phase_cfg: Mapping[str, Any],
        *,
        cause_event: Event,
        step_index: int,
    ) -> tuple[ProposedPrimitive, ...]:
        proposals: list[ProposedPrimitive] = []
        reason = f"Static phase script advancing to step {step_index + 1}"
        if phase_cfg.get("topology") is not None:
            topo_params: dict[str, Any] = {"graph": str(phase_cfg["topology"])}
            if isinstance(phase_cfg.get("roles"), Mapping):
                topo_params["roles"] = dict(phase_cfg["roles"])
            proposals.append(
                ProposedPrimitive(
                    primitive=Primitive(name="topology.reconfigure", params=topo_params),
                    justification=reason,
                    cause=cause_event.event_id,
                )
            )
        if phase_cfg.get("decision") is not None:
            dec_params: dict[str, Any] = {"protocol": str(phase_cfg["decision"])}
            if isinstance(phase_cfg.get("decision_config"), Mapping):
                dec_params["config"] = dict(phase_cfg["decision_config"])
            proposals.append(
                ProposedPrimitive(
                    primitive=Primitive(name="decision.switch", params=dec_params),
                    justification=reason,
                    cause=cause_event.event_id,
                )
            )
        if phase_cfg.get("interaction") is not None:
            int_params: dict[str, Any] = {"protocol": str(phase_cfg["interaction"])}
            if isinstance(phase_cfg.get("interaction_config"), Mapping):
                int_params["config"] = dict(phase_cfg["interaction_config"])
            proposals.append(
                ProposedPrimitive(
                    primitive=Primitive(name="interaction.switch", params=int_params),
                    justification=reason,
                    cause=cause_event.event_id,
                )
            )
        return tuple(proposals)

    def on_event(self, ctx: PluginContext, event: Event) -> Effects:
        if event.type == "agent.health.changed":
            return self._recovery.on_event(ctx, event)
        recovery_effects = (
            tuple(self._recovery.on_event(ctx, event))
            if event.type == "candidate.published"
            else ()
        )
        limit_effects = tuple(self._limits.on_event(ctx, event))
        if self._limits.handles(event):
            return limit_effects
        return (*recovery_effects, *limit_effects, *self._on_policy_event(ctx, event))

    def _on_policy_event(self, ctx: PluginContext, event: Event) -> Effects:
        prog = self._progress.get(ctx.run_id)
        if prog is None or prog.terminated or not prog.phases:
            return ()

        step = prog.phases[min(prog.current_index, len(prog.phases) - 1)]

        if event.type == "phase.exit_condition_met":
            if bool(step.get("evaluate_on_exit", False)) and not prog.eval_requested_for_step:
                prog.eval_requested_for_step = True
                return (
                    ProposedPrimitive(
                        primitive=Primitive(
                            name="evaluation.request",
                            params={"category": str(step.get("eval_category", "artifact"))},
                        ),
                        justification="Static script requests evaluation on phase exit",
                        cause=event.event_id,
                    ),
                )
            if bool(step.get("decide_on_exit", False)) and not prog.decision_requested_for_step:
                prog.decision_requested_for_step = True
                return (
                    ProposedPrimitive(
                        primitive=Primitive(
                            name="decision.request",
                            params={"reason": "static_phase_exit"},
                        ),
                        justification="Static script requests decision on phase exit",
                        cause=event.event_id,
                    ),
                )
            return self._advance_next_phase(prog, event)

        if event.type in {"evaluation.failed", "evaluation.superseded"}:
            # Release pending evaluation wait flag so an explicit retry or next exit can proceed.
            prog.eval_requested_for_step = False
            return ()

        if event.type == "evaluation.completed" and prog.eval_requested_for_step:
            if bool(step.get("decide_on_exit", True)) and not prog.decision_requested_for_step:
                prog.decision_requested_for_step = True
                return (
                    ProposedPrimitive(
                        primitive=Primitive(
                            name="decision.request",
                            params={"reason": "static_evaluation_completed"},
                        ),
                        justification="Static script requests decision after evaluation",
                        cause=event.event_id,
                    ),
                )
            return self._advance_next_phase(prog, event)

        if event.type == "decision.completed":
            if bool(event.payload.get("accepted")) and bool(
                step.get("terminate_on_decision", True)
            ):
                prog.terminated = True
                term_params: dict[str, Any] = {
                    "outcome": "accepted",
                    "reason": "Static phase script completed with accepted decision",
                }
                if event.payload.get("selected_candidate_id") is not None:
                    term_params["selected_candidate_id"] = str(
                        event.payload["selected_candidate_id"]
                    )
                return (
                    ProposedPrimitive(
                        primitive=Primitive(name="run.terminate", params=term_params),
                        justification="Static script terminates run on accepted decision",
                        cause=event.event_id,
                    ),
                )
            return self._advance_next_phase(prog, event)

        return ()

    def _advance_next_phase(self, prog: _ScriptProgress, event: Event) -> Effects:
        next_idx = prog.current_index + 1
        if next_idx >= len(prog.phases):
            # Final step: re-arm it so a later exit (e.g. a new revision after a rejected
            # decision) requests evaluation/decision again instead of stalling (M6-T1).
            prog.eval_requested_for_step = False
            prog.decision_requested_for_step = False
            return ()
        prog.current_index = next_idx
        prog.eval_requested_for_step = False
        prog.decision_requested_for_step = False
        return self._propose_phase_switch(
            prog.phases[next_idx],
            cause_event=event,
            step_index=next_idx,
        )

    def on_deactivate(self, ctx: PluginContext) -> Effects:
        prog = self._progress.pop(ctx.run_id, None)
        self._recovery.deactivate(ctx.run_id)
        self._limits.deactivate(ctx.run_id)
        return (
            Done(
                result={
                    "policy": self.id,
                    "completed_step_index": prog.current_index if prog is not None else 0,
                }
            ),
        )


__all__ = ["StaticPhaseScriptPolicy"]
