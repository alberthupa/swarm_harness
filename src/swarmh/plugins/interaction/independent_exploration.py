"""Independent exploration interaction protocol plugin (M4-T5, arch §10.4)."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from swarmh.core.domain import (
    AgentDirective,
    AgentId,
    Done,
    Effect,
    Effects,
    Emit,
    Event,
    PluginContext,
    PluginKind,
    Primitive,
    ProposedPrimitive,
    RunId,
)


def _active_agents(state: Mapping[str, Any]) -> tuple[str, ...]:
    raw = state.get("active_agents", ())
    if isinstance(raw, (list, tuple)):
        return tuple(str(a) for a in raw)
    return ()


_NON_PHASE_TIMER_KINDS: frozenset[str] = frozenset(
    {"health_watch", "limit_retry", "approval_timeout", "interaction_clock"}
)


def _is_deadline_event(event: Event) -> bool:
    if event.type == "deadline.reached":
        return str(event.payload.get("kind") or "") not in _NON_PHASE_TIMER_KINDS
    return (
        event.type == "internal.signal.recorded"
        and event.payload.get("primitive") == "deadline.reached"
        and str(event.payload.get("kind") or "") not in _NON_PHASE_TIMER_KINDS
    )


class IndependentExplorationPlugin:
    """Interaction plugin: agents independently produce hypotheses + candidates (arch §10.4).

    Required outputs: hypothesis + candidate per proposer.
    Completion trigger: N distinct proposals (default: active agent count, min 1) or timeout.
    """

    def __init__(self) -> None:
        self._schema: Mapping[str, Any] = MappingProxyType(
            {
                "type": "object",
                "properties": {
                    "min_proposals": {"type": "integer", "minimum": 1},
                    "require_hypothesis": {"type": "boolean"},
                },
            }
        )
        self._configs: dict[RunId, dict[str, Any]] = {}
        self._exit_emitted: dict[RunId, bool] = {}

    @property
    def id(self) -> str:
        return "independent_exploration"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def kind(self) -> PluginKind:
        return PluginKind.INTERACTION

    @property
    def config_schema(self) -> Mapping[str, Any]:
        return self._schema

    def on_activate(self, ctx: PluginContext, config: Mapping[str, Any]) -> Effects:
        active = _active_agents(ctx.state)
        default_min = max(1, len(active))
        explicit_min = config.get("min_proposals") is not None
        min_proposals = int(config["min_proposals"]) if explicit_min else default_min
        require_hypothesis = bool(config.get("require_hypothesis", True))
        self._configs[ctx.run_id] = {
            "min_proposals": max(1, min_proposals),
            "explicit_min": explicit_min,
            "require_hypothesis": require_hypothesis,
        }
        self._exit_emitted[ctx.run_id] = False

        aim = str(ctx.state.get("aim") or "the run objective")
        run = str(ctx.run_id)
        directives: list[Effect] = []
        for agent_id in active:
            text = (
                f"[interaction: independent_exploration] Work independently on: {aim}. "
                "Execute via your shell/bash tool (do NOT just print commands as text): "
                f"`swarmh hypothesis.add --run {run} --hypothesis-id hyp-{agent_id}-1 "
                '--statement "..."` and '
                f"`swarmh candidate.publish --run {run} --candidate-id cand-{agent_id}-1 "
                '--summary "..."`.'
            )
            directives.append(
                AgentDirective(
                    to=AgentId(agent_id),
                    text=text,
                    metadata={"protocol": self.id, "phase": "activate"},
                )
            )
        return tuple(directives)

    def brief_for(
        self, ctx: PluginContext, agent_id: str, config: Mapping[str, Any]
    ) -> dict[str, Any]:
        cfg = self._configs.get(ctx.run_id) or dict(config)
        require_hyp = bool(cfg.get("require_hypothesis", True))
        cands = ctx.state.get("candidates", {})
        hyps = ctx.state.get("hypotheses", {})
        has_hyp = isinstance(hyps, Mapping) and any(
            isinstance(r, Mapping) and str(r.get("author_id")) == agent_id for r in hyps.values()
        )
        has_cand = isinstance(cands, Mapping) and any(
            isinstance(r, Mapping) and str(r.get("author_id")) == agent_id for r in cands.values()
        )
        topo = str(ctx.state.get("topology") or "mesh")
        announce_tool = "message_send" if topo == "mesh" else "blackboard_post"
        req = ["hypothesis_add", "candidate_publish"] if require_hyp else ["candidate_publish"]
        tool_line = (
            f"Required tools: `hypothesis_add` (id `hyp-{agent_id}-1`), "
            f"`candidate_publish` (id `cand-{agent_id}-1`)."
            if require_hyp
            else (
                f"Required tool: `candidate_publish` "
                f"(id `cand-{agent_id}-1`; `hypothesis_add` optional)."
            )
        )
        lines = [
            f"Phase: independent_exploration (topology: {topo}).",
            "Produce an independent concrete candidate for the run objective.",
            f"Your status: hypothesis={'recorded' if has_hyp else 'missing'}, "
            f"candidate={'published' if has_cand else 'missing'}.",
            tool_line,
            f"After publishing, announce a short summary via `{announce_tool}` "
            "and end your turn so peer messages arrive.",
        ]
        return {
            "protocol": self.id,
            "required_outputs": req,
            "text": "\n".join(lines),
        }

    def on_event(self, ctx: PluginContext, event: Event) -> Effects:
        if self._exit_emitted.get(ctx.run_id, False):
            return ()

        cfg = self._configs.get(ctx.run_id, {"min_proposals": 1, "require_hypothesis": True})
        min_proposals = int(cfg["min_proposals"])
        require_hypothesis = bool(cfg["require_hypothesis"])

        candidates = ctx.state.get("candidates", {})
        hypotheses = ctx.state.get("hypotheses", {})
        cand_map = candidates if isinstance(candidates, Mapping) else {}
        hyp_map = hypotheses if isinstance(hypotheses, Mapping) else {}

        open_hyps = {
            str(hid): rec
            for hid, rec in hyp_map.items()
            if isinstance(rec, Mapping) and rec.get("status") == "open"
        }

        if _is_deadline_event(event):
            self._exit_emitted[ctx.run_id] = True
            cand_ids = sorted(str(cid) for cid in cand_map)
            return (
                Emit(
                    event_type="phase.exit_condition_met",
                    payload={
                        "protocol": self.id,
                        "reason": "timeout",
                        "candidate_ids": cand_ids,
                        "hypothesis_ids": sorted(open_hyps.keys()),
                    },
                ),
            )

        if event.type not in {
            "candidate.published",
            "hypothesis.added",
            "agent.killed",
            "agent.exited",
        }:
            return ()

        if not cand_map:
            return ()

        distinct_authors = {
            str(rec.get("author_id", cid))
            for cid, rec in cand_map.items()
            if isinstance(rec, Mapping)
        }
        active = _active_agents(ctx.state)
        explicit_min = bool(cfg.get("explicit_min", False))
        effective_min = (
            min_proposals if explicit_min or not active else max(1, min(min_proposals, len(active)))
        )
        needed_authors = min(effective_min, len(active)) if active else effective_min
        if len(cand_map) < effective_min or len(distinct_authors) < needed_authors:
            return ()
        if require_hypothesis and len(open_hyps) < effective_min:
            return ()

        self._exit_emitted[ctx.run_id] = True
        cand_ids = sorted(str(cid) for cid in cand_map)
        hyp_ids = sorted(open_hyps.keys())
        return (
            Emit(
                event_type="phase.exit_condition_met",
                payload={
                    "protocol": self.id,
                    "reason": "distinct_proposals_reached",
                    "candidate_ids": cand_ids,
                    "hypothesis_ids": hyp_ids,
                },
            ),
            ProposedPrimitive(
                primitive=Primitive(
                    name="evaluation.request",
                    params={"category": "artifact", "candidate_ids": cand_ids},
                ),
                justification=(
                    f"Independent exploration produced {len(cand_ids)} distinct candidates"
                ),
                cause=event.event_id,
            ),
        )

    def on_deactivate(self, ctx: PluginContext) -> Effects:
        met = self._exit_emitted.pop(ctx.run_id, False)
        self._configs.pop(ctx.run_id, None)
        return (Done(result={"protocol": self.id, "exit_condition_met": met}),)


__all__ = ["IndependentExplorationPlugin"]
