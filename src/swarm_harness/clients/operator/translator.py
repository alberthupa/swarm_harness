"""Natural language -> registry primitives for the operator agent (M8-T4, arch §14).

A `Translator` only *proposes* calls; the operator previews them (daemon-side validation
against the registry) and submits nothing without confirmation. `RuleTranslator` is the
deterministic, offline translator used by `swarm operator` and the tests. An LLM-backed
operator plugs in through MCP instead (`mcp_server.py`): there the model is the translator and
the same preview/confirm gate applies.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from swarm_harness.clients.command_line import PaletteError, parse_palette
from swarm_harness.sdk.surface import RegistrySurface, load_surface

TOPOLOGIES = ("isolated", "star", "mesh", "blackboard", "ring", "hierarchy", "sparse", "linear")
DIMENSIONS = ("topology", "interaction", "decision", "objective", "config", "budget", "roster")


@dataclass(frozen=True, slots=True)
class ProposedCall:
    primitive: str
    params: dict[str, Any] = field(default_factory=dict)
    mode: str = "command"
    rationale: str = ""


@dataclass(frozen=True, slots=True)
class OperatorContext:
    """What a translator may look at: the request, the run's view, the registry surface."""

    run_id: str
    pending_approvals: Sequence[str] = ()
    agents: Sequence[str] = ()
    surface: RegistrySurface = field(default_factory=load_surface)


class Translator(Protocol):
    def translate(self, text: str, ctx: OperatorContext) -> list[ProposedCall]: ...


_Rule = Callable[[re.Match[str], OperatorContext, str], list[ProposedCall]]


def _approve(m: re.Match[str], ctx: OperatorContext, text: str) -> list[ProposedCall]:
    target = m.group("target")
    if target and target.startswith("cmd_"):
        ids = [target]
    elif target in {"all", "everything"}:
        ids = list(ctx.pending_approvals)
    else:
        ids = list(ctx.pending_approvals[:1])
    return [
        ProposedCall("approval.grant", {"command_id": cid}, rationale=f"approve {cid}")
        for cid in ids
    ]


def _deny(m: re.Match[str], ctx: OperatorContext, text: str) -> list[ProposedCall]:
    target = m.group("target")
    reason = (m.group("reason") or "denied by operator").strip()
    if target and target.startswith("cmd_"):
        ids = [target]
    elif target in {"all", "everything"}:
        ids = list(ctx.pending_approvals)
    else:
        ids = list(ctx.pending_approvals[:1])
    return [
        ProposedCall(
            "approval.deny", {"command_id": cid, "reason": reason}, rationale=f"deny {cid}"
        )
        for cid in ids
    ]


def _agent_rule(primitive: str) -> _Rule:
    def _rule(m: re.Match[str], ctx: OperatorContext, text: str) -> list[ProposedCall]:
        agent = m.group("agent")
        return [ProposedCall(primitive, {"agent_id": agent}, rationale=f"{primitive} {agent}")]

    return _rule


def _const(primitive: str, **params: Any) -> _Rule:
    def _rule(m: re.Match[str], ctx: OperatorContext, text: str) -> list[ProposedCall]:
        filled = {k: (text if v is _TEXT else v) for k, v in params.items()}
        return [ProposedCall(primitive, filled, rationale=text)]

    return _rule


_TEXT = object()

_RULES: tuple[tuple[re.Pattern[str], _Rule], ...] = (
    (
        re.compile(r"^(approve|grant|accept)( (?P<target>all|everything|cmd_[\w-]+))?\b"),
        _approve,
    ),
    (
        re.compile(
            r"^(deny|reject|veto)( (?P<target>all|everything|cmd_[\w-]+))?"
            r"(( because| reason:?|:)? (?P<reason>.+))?$"
        ),
        _deny,
    ),
    (re.compile(r"^(pause|hold)\b"), _const("run.pause", reason=_TEXT)),
    (re.compile(r"^(resume|continue|unpause)\b"), _const("run.resume", reason=_TEXT)),
    (
        re.compile(r"^(stop|abort|terminate|cancel|kill) (the )?(run|swarm|everything)\b"),
        _const("run.terminate", outcome="aborted", reason=_TEXT),
    ),
    (
        re.compile(r"^(?:kill|stop) (?:agent )?(?P<agent>[\w-]+)$"),
        _agent_rule("agent.kill"),
    ),
    (re.compile(r"^(?:nudge|poke|ping) (?:agent )?(?P<agent>[\w-]+)"), _agent_rule("agent.nudge")),
    (re.compile(r"^(?:restart) (?:agent )?(?P<agent>[\w-]+)"), _agent_rule("agent.restart")),
    (
        re.compile(r"^(evaluate|run (the )?(tests|evaluation)|check (the )?candidates?)\b"),
        _const("evaluation.request", category="artifact"),
    ),
    (
        re.compile(r"^(decide|make a decision|call a vote)\b"),
        _const("decision.request", reason=_TEXT),
    ),
    (re.compile(r"^(escalate|help|alert)\b"), _const("escalate", reason=_TEXT)),
)


class RuleTranslator:
    """Deterministic phrase rules; falls back to explicit `primitive param=value` syntax."""

    def translate(self, text: str, ctx: OperatorContext) -> list[ProposedCall]:
        normalized = " ".join(text.strip().lower().split())
        first = normalized.split(" ", 1)[0] if normalized else ""
        if first == "propose" or ctx.surface.get(first) is not None:
            # Explicit registry syntax wins over phrase rules.
            try:
                explicit = parse_palette(text, ctx.surface, pending=ctx.pending_approvals)
            except PaletteError:
                return []
            return [ProposedCall(explicit.primitive, explicit.params, explicit.mode, text.strip())]
        for pattern, rule in _RULES:
            m = pattern.search(normalized)
            if m:
                return rule(m, ctx, text.strip())
        topo = re.search(
            r"\b(?:switch|change|move|go|reconfigure)\b.*\b(?P<graph>"
            + "|".join(TOPOLOGIES)
            + r")\b",
            normalized,
        ) or re.search(r"\b(?P<graph>" + "|".join(TOPOLOGIES) + r") topology\b", normalized)
        if topo:
            return [
                ProposedCall(
                    "topology.reconfigure", {"graph": topo.group("graph")}, rationale=text.strip()
                )
            ]
        lock = re.search(r"^(?P<verb>lock|freeze|unlock|unfreeze) (the )?(?P<dim>\w+)", normalized)
        if lock and lock.group("dim") in DIMENSIONS:
            primitive = "lock.set" if lock.group("verb") in {"lock", "freeze"} else "lock.clear"
            return [ProposedCall(primitive, {"dimension": lock.group("dim")}, rationale=text)]
        budget = re.search(
            r"budget.* (?P<n>\d[\d_,]*) ?(?P<unit>tokens|turns|usd|dollars|\$)", normalized
        )
        if budget:
            n = int(budget.group("n").replace(",", "").replace("_", ""))
            unit = budget.group("unit")
            key = {"tokens": "max_tokens", "turns": "max_turns"}.get(unit, "max_cost_usd")
            return [ProposedCall("budget.set", {key: n}, rationale=text.strip())]
        return []


__all__ = ["OperatorContext", "ProposedCall", "RuleTranslator", "Translator"]
