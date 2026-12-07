"""Pure hybrid control policy plugin combining deterministic rules and agent proposals (M5-T3)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from swarm_harness.core.domain import (
    Done,
    Effects,
    Event,
    PluginContext,
    PluginKind,
    Primitive,
    ProposedPrimitive,
    RunId,
)
from swarm_harness.plugins.policy.rule_table import RuleTableControlPolicy

DEFAULT_AGENT_PROPOSAL_ALLOWLIST: frozenset[str] = frozenset(
    {
        "interaction.switch",
        "topology.reconfigure",
        "decision.switch",
        "decision.request",
        "evaluation.request",
        "hypothesis.reopen",
        "escalate",
    }
)


class HybridControlPolicy:
    """Combines RuleTableControlPolicy with vetted agent proposals (arch §9, §11.3)."""

    @property
    def id(self) -> str:
        return "hybrid"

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
                "rules": {"type": "array"},
                "agent_proposal_allowlist": {"type": "array"},
            },
        }

    def __init__(self) -> None:
        self._rule_policy = RuleTableControlPolicy()
        self._allowlists: dict[RunId, frozenset[str]] = {}

    def on_activate(self, ctx: PluginContext, config: Mapping[str, Any]) -> Effects:
        raw_allow = config.get("agent_proposal_allowlist")
        if isinstance(raw_allow, (list, tuple)):
            self._allowlists[ctx.run_id] = frozenset(str(x) for x in raw_allow)
        else:
            self._allowlists[ctx.run_id] = DEFAULT_AGENT_PROPOSAL_ALLOWLIST
        return self._rule_policy.on_activate(ctx, config)

    def evaluate_agent_proposal(
        self,
        ctx: PluginContext,
        *,
        agent_id: str,
        primitive: Primitive,
        justification: str | None = None,
    ) -> tuple[ProposedPrimitive, ...]:
        """Vet a swarm agent's proposed primitive against the hybrid policy allowlist."""
        allowlist = self._allowlists.get(ctx.run_id, DEFAULT_AGENT_PROPOSAL_ALLOWLIST)
        if primitive.name not in allowlist:
            return ()
        return (
            ProposedPrimitive(
                primitive=primitive,
                justification=justification or f"hybrid:approved_agent_proposal:{agent_id}",
            ),
        )

    def on_event(self, ctx: PluginContext, event: Event) -> Effects:
        rule_effects = list(self._rule_policy.on_event(ctx, event))
        # Deterministic rules take precedence; if no rule fired and event carries a
        # recommendation (e.g., evaluator recommended_action), translate allowed ones.
        if not rule_effects and event.type == "evaluation.completed":
            rec = event.payload.get("recommended_action")
            if isinstance(rec, str) and rec.startswith("SWITCH_INTERACTION:"):
                proto = rec.split(":", 1)[1].strip()
                if proto:
                    rule_effects.append(
                        ProposedPrimitive(
                            primitive=Primitive(
                                name="interaction.switch",
                                params={"protocol": proto},
                            ),
                            justification=f"Evaluator recommended_action={rec}",
                            cause=event.event_id,
                        )
                    )
        return tuple(rule_effects)

    def on_deactivate(self, ctx: PluginContext) -> Effects:
        self._allowlists.pop(ctx.run_id, None)
        self._rule_policy.on_deactivate(ctx)
        return (Done(result={"policy": self.id}),)


__all__ = ["DEFAULT_AGENT_PROPOSAL_ALLOWLIST", "HybridControlPolicy"]
