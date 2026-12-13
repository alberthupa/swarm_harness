"""Shared scaffolding for the M9 interaction protocol plugins (arch_summary.md §9, §10.4).

Every protocol is a pure plugin: it reads the immutable `ctx.state` view, keeps only per-run
bookkeeping it can rebuild by replaying events (crash recovery replays them, ADR 0013), and
returns Effects. The base class handles identity, config, the activation directives, the
deadline/timeout exit, and the exactly-once `phase.exit_condition_met` guard.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any, ClassVar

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


def active_agents(state: Mapping[str, Any]) -> tuple[str, ...]:
    raw = state.get("active_agents", ())
    if isinstance(raw, (list, tuple)):
        return tuple(str(a) for a in raw)
    return ()


def mapping(state: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    raw = state.get(key)
    return raw if isinstance(raw, Mapping) else {}


def posts(state: Mapping[str, Any], *topics: str) -> list[Mapping[str, Any]]:
    raw = state.get("posts", ())
    if not isinstance(raw, (list, tuple)):
        return []
    wanted = set(topics)
    return [
        p for p in raw if isinstance(p, Mapping) and (not wanted or str(p.get("topic")) in wanted)
    ]


def tags(post: Mapping[str, Any]) -> list[str]:
    return [str(t) for t in post.get("tags", ())]


_NON_PHASE_TIMER_KINDS: frozenset[str] = frozenset(
    {"health_watch", "limit_retry", "approval_timeout", "interaction_clock"}
)


def is_deadline_event(event: Event) -> bool:
    if event.type == "deadline.reached":
        return str(event.payload.get("kind") or "") not in _NON_PHASE_TIMER_KINDS
    return (
        event.type == "internal.signal.recorded"
        and event.payload.get("primitive") == "deadline.reached"
        and str(event.payload.get("kind") or "") not in _NON_PHASE_TIMER_KINDS
    )


def propose(
    name: str, params: Mapping[str, Any], justification: str, event: Event
) -> ProposedPrimitive:
    return ProposedPrimitive(
        primitive=Primitive(name=name, params=dict(params)),
        justification=justification,
        cause=event.event_id,
    )


Outcome = tuple[str | None, dict[str, Any], Sequence[Effect]]


class InteractionProtocolBase:
    """Base for pure interaction protocols with an exactly-once exit condition."""

    plugin_id: str = ""
    plugin_version: str = "1.0.0"
    schema_properties: ClassVar[Mapping[str, Any]] = MappingProxyType({})
    # Event types that can change completion; others are ignored cheaply.
    trigger_events: frozenset[str] = frozenset()

    def __init__(self) -> None:
        self._schema: Mapping[str, Any] = MappingProxyType(
            {"type": "object", "properties": dict(self.schema_properties)}
        )
        self._configs: dict[RunId, dict[str, Any]] = {}
        self._exit_emitted: dict[RunId, bool] = {}

    # ---------------------------------------------------------------- PluginInterface
    @property
    def id(self) -> str:
        return self.plugin_id

    @property
    def version(self) -> str:
        return self.plugin_version

    @property
    def kind(self) -> PluginKind:
        return PluginKind.INTERACTION

    @property
    def config_schema(self) -> Mapping[str, Any]:
        return self._schema

    def on_activate(self, ctx: PluginContext, config: Mapping[str, Any]) -> Effects:
        self._configs[ctx.run_id] = self.resolve_config(ctx.state, config)
        self._exit_emitted[ctx.run_id] = False
        aim = str(ctx.state.get("aim") or "the run objective")
        cfg = self._configs[ctx.run_id]
        out: list[Effect] = []
        for agent_id in active_agents(ctx.state):
            text = self.directive_for_run(ctx.run_id, agent_id, aim, cfg)
            out.append(
                AgentDirective(
                    to=AgentId(agent_id),
                    text=f"[interaction: {self.id}] {text}",
                    metadata={"protocol": self.id, "phase": "activate"},
                )
            )
        return tuple(out)

    def directive_for_run(
        self, run_id: RunId, agent_id: str, aim: str, cfg: Mapping[str, Any]
    ) -> str:
        """Render the activation directive for `run_id` (defaults to `directive(...)`)."""
        _ = run_id
        return self.directive(agent_id, aim, cfg)

    def brief_for(
        self, ctx: PluginContext, agent_id: str, config: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Default shell-free protocol brief for MCP `agent.brief`."""
        cfg = self._configs.get(ctx.run_id) or self.resolve_config(ctx.state, config)
        aim = str(ctx.state.get("aim") or "the run objective")
        text = self.directive(agent_id, aim, cfg)
        lines = [
            f"Phase: {self.id} (topology: {ctx.state.get('topology') or 'mesh'}).",
            text,
            "Use the swarmh MCP tools directly, then end your turn so updates arrive.",
        ]
        return {
            "protocol": self.id,
            "required_outputs": [self.id],
            "text": "\n".join(lines),
        }

    def on_event(self, ctx: PluginContext, event: Event) -> Effects:
        if self._exit_emitted.get(ctx.run_id, False):
            return ()
        cfg = self._configs.get(ctx.run_id)
        if cfg is None:
            cfg = self.resolve_config(ctx.state, {})
            self._configs[ctx.run_id] = cfg
        if is_deadline_event(event):
            return self._exit(ctx.run_id, "timeout", self.timeout_payload(ctx.state, cfg))
        if self.trigger_events and event.type not in self.trigger_events:
            return ()
        outcome = self.evaluate(ctx, event, cfg)
        if outcome is None:
            return ()
        reason, payload, follow_up = outcome
        if reason is None:
            # Progress without completion (e.g. ask for a smoke check); no exit yet.
            return tuple(follow_up)
        return (*self._exit(ctx.run_id, reason, payload), *follow_up)

    def on_deactivate(self, ctx: PluginContext) -> Effects:
        met = self._exit_emitted.pop(ctx.run_id, False)
        self._configs.pop(ctx.run_id, None)
        self.reset(ctx.run_id)
        return (Done(result={"protocol": self.id, "exit_condition_met": met}),)

    # ---------------------------------------------------------------- subclass hooks
    def resolve_config(self, state: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
        _ = state
        return dict(config)

    def directive(self, agent_id: str, aim: str, cfg: Mapping[str, Any]) -> str:
        raise NotImplementedError

    def evaluate(self, ctx: PluginContext, event: Event, cfg: Mapping[str, Any]) -> Outcome | None:
        """Return `(reason, exit_payload, follow_up_effects)` once complete, else None.

        A `None` reason returns the follow-up effects without completing the phase.
        """
        raise NotImplementedError

    def timeout_payload(self, state: Mapping[str, Any], cfg: Mapping[str, Any]) -> dict[str, Any]:
        _ = cfg
        return {"candidate_ids": sorted(str(c) for c in mapping(state, "candidates"))}

    def reset(self, run_id: RunId) -> None:
        """Drop per-run bookkeeping beyond config/exit flags (override when kept)."""
        _ = run_id

    # ---------------------------------------------------------------- helpers
    def _exit(self, run_id: RunId, reason: str, payload: Mapping[str, Any]) -> tuple[Effect, ...]:
        self._exit_emitted[run_id] = True
        return (
            Emit(
                event_type="phase.exit_condition_met",
                payload={"protocol": self.id, "reason": reason, **dict(payload)},
            ),
        )


__all__ = [
    "InteractionProtocolBase",
    "Outcome",
    "active_agents",
    "is_deadline_event",
    "mapping",
    "posts",
    "propose",
    "tags",
]
