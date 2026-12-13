"""Argumentation protocols: negotiation, adversarial reasoning, synthesis (M9-T2, arch §10.4)."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any, ClassVar

from swarmh.core.domain import AgentDirective, AgentId, Effect, Effects, Event, PluginContext, RunId
from swarmh.plugins.interaction._base import (
    InteractionProtocolBase,
    Outcome,
    active_agents,
    mapping,
    posts,
    propose,
    tags,
)

_ATTACK_TOPICS = ("falsification", "counterexample")


class NegotiationPlugin(InteractionProtocolBase):
    """Negotiation: trade-off proposals; done when an acceptable compromise is reached.

    Agents post trade-off proposals (`blackboard.post topic=proposal`, tagging any candidates
    the deal covers) and answer them with `topic=accept` / `topic=reject` posts tagged with the
    proposal's post id. Each agent's latest stance counts. A proposal is a compromise once at
    least `quorum_fraction` of the other active agents currently accept it.
    """

    plugin_id = "negotiation"
    schema_properties: ClassVar[Mapping[str, Any]] = {
        "quorum_fraction": {"type": "number", "exclusiveMinimum": 0},
    }
    trigger_events = frozenset({"blackboard.posted"})

    def resolve_config(self, state: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
        _ = state
        return {"quorum_fraction": min(1.0, float(config.get("quorum_fraction", 1.0)))}

    def directive(self, agent_id: str, aim: str, cfg: Mapping[str, Any]) -> str:
        _ = (agent_id, cfg)
        return (
            f"Negotiate a compromise on '{aim}'. State trade-offs with `blackboard.post "
            "topic=proposal` (tag the candidates it covers); answer proposals with "
            "topic=accept or topic=reject, tagged with the proposal's post id."
        )

    def brief_for(
        self, ctx: PluginContext, agent_id: str, config: Mapping[str, Any]
    ) -> dict[str, Any]:
        _ = (agent_id, config)
        proposals = [str(p.get("post_id")) for p in posts(ctx.state, "proposal")]
        cands = sorted(str(c) for c in mapping(ctx.state, "candidates"))
        lines = [
            f"Phase: negotiation (candidates: {', '.join(cands) or '(none yet)'}; "
            f"open proposals: {', '.join(proposals) or '(none yet)'}).",
            "Publish your candidate if needed (`candidate_publish`), propose trade-offs via "
            "`blackboard_post` (`topic='proposal'`, `tags=['<candidate_id>', ...]`), and answer "
            "peer proposals with `blackboard_post` (`topic='accept'` or `topic='reject'`, "
            "`tags=['<proposal_post_id>']`). End your turn after acting.",
        ]
        return {
            "protocol": self.id,
            "required_outputs": ["blackboard_post (topic=proposal|accept|reject)"],
            "text": "\n".join(lines),
        }

    def evaluate(self, ctx: PluginContext, event: Event, cfg: Mapping[str, Any]) -> Outcome | None:
        agents = set(active_agents(ctx.state))
        stances: dict[str, dict[str, tuple[int, str]]] = {}
        for p in posts(ctx.state, "accept", "reject"):
            for pid in tags(p):
                prev = stances.setdefault(pid, {}).get(str(p.get("author_id")))
                seq = int(p.get("at_seq", 0))
                if prev is None or seq >= prev[0]:
                    stances[pid][str(p.get("author_id"))] = (seq, str(p.get("topic")))
        cands = mapping(ctx.state, "candidates")
        for proposal in sorted(posts(ctx.state, "proposal"), key=lambda p: int(p.get("at_seq", 0))):
            pid = str(proposal.get("post_id"))
            proposer = str(proposal.get("author_id"))
            others = sorted(agents - {proposer})
            if not others:
                continue
            accepted = sorted(
                a
                for a, (_, topic) in stances.get(pid, {}).items()
                if topic == "accept" and a in others
            )
            needed = math.ceil(cfg["quorum_fraction"] * len(others))
            if len(accepted) < needed:
                continue
            covered = sorted(t for t in tags(proposal) if t in cands)
            payload: dict[str, Any] = {
                "proposal_id": pid,
                "proposer": proposer,
                "acceptors": accepted,
                "terms": str(proposal.get("body", "")),
                "candidate_ids": covered,
            }
            follow = (
                (
                    propose(
                        "decision.request",
                        {"candidate_ids": covered, "reason": f"negotiated compromise {pid}"},
                        "Negotiation reached an acceptable compromise",
                        event,
                    ),
                )
                if covered
                else ()
            )
            return "compromise_reached", payload, follow
        return None


class AdversarialReasoningPlugin(InteractionProtocolBase):
    """Adversarial reasoning: falsification tests and counterexamples against hypotheses.

    Each hypothesis must be attacked (`blackboard.post topic=falsification|counterexample`
    tagged with the hypothesis id) by at least `min_attacks` agents other than its author.
    A dismissed hypothesis is falsified. An open one survives only once it is rebutted
    (`topic=rebuttal`, tagged with its id) after its latest attack. Done when every
    hypothesis is either falsified or a rebutted survivor.
    """

    plugin_id = "adversarial_reasoning"
    schema_properties: ClassVar[Mapping[str, Any]] = {
        "min_attacks": {"type": "integer", "minimum": 1},
        "require_rebuttal": {"type": "boolean"},
    }
    trigger_events = frozenset(
        {"blackboard.posted", "hypothesis.added", "hypothesis.dismissed", "hypothesis.reopened"}
    )

    def resolve_config(self, state: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
        _ = state
        return {
            "min_attacks": int(config.get("min_attacks", 1)),
            "require_rebuttal": bool(config.get("require_rebuttal", True)),
        }

    def directive(self, agent_id: str, aim: str, cfg: Mapping[str, Any]) -> str:
        _ = (agent_id, cfg)
        return (
            f"Adversarial round on '{aim}': try to falsify your peers' hypotheses with "
            "`blackboard.post topic=falsification` or `topic=counterexample` (tag the hypothesis "
            "id). Defend your own with `topic=rebuttal`, or dismiss it if it was falsified."
        )

    def brief_for(
        self, ctx: PluginContext, agent_id: str, config: Mapping[str, Any]
    ) -> dict[str, Any]:
        _ = (agent_id, config)
        hyps = [
            str(hid)
            for hid, rec in sorted(mapping(ctx.state, "hypotheses").items())
            if isinstance(rec, Mapping) and rec.get("status") == "open"
        ]
        extra_arg = (
            " Also post `blackboard_post` (`topic='argument'`, "
            "`tags=['<candidate_id>', 'pro'|'con']`) for argument-based selection."
            if ctx.state.get("decision_protocol") == "argument_based"
            else ""
        )
        lines = [
            f"Phase: adversarial_reasoning (open hypotheses: {', '.join(hyps) or '(none yet)'}).",
            "Record hypotheses (`hypothesis_add`) and candidates (`candidate_publish`) if none "
            "exist yet. Attack peer hypotheses via `blackboard_post` (`topic='falsification'` or "
            "`'counterexample'`, `tags=['<hypothesis_id>']`), and defend your own with "
            "`topic='rebuttal'` or `hypothesis_dismiss`." + extra_arg,
            "End your turn after acting so attacks and rebuttals arrive.",
        ]
        return {
            "protocol": self.id,
            "required_outputs": [
                "hypothesis_add",
                "blackboard_post (topic=falsification|counterexample|rebuttal)",
            ],
            "text": "\n".join(lines),
        }

    def evaluate(self, ctx: PluginContext, event: Event, cfg: Mapping[str, Any]) -> Outcome | None:
        hyps = {
            str(hid): rec
            for hid, rec in mapping(ctx.state, "hypotheses").items()
            if isinstance(rec, Mapping)
        }
        if not hyps:
            return None
        attacks = posts(ctx.state, *_ATTACK_TOPICS)
        rebuttals = posts(ctx.state, "rebuttal")
        survivors: list[str] = []
        falsified: list[str] = []
        for hid, rec in sorted(hyps.items()):
            author = str(rec.get("author_id"))
            hits = [p for p in attacks if hid in tags(p) and str(p.get("author_id")) != author]
            if len({str(p.get("author_id")) for p in hits}) < int(cfg["min_attacks"]):
                return None
            if rec.get("status") == "dismissed":
                falsified.append(hid)
                continue
            last_attack = max(int(p.get("at_seq", 0)) for p in hits)
            rebutted = any(
                hid in tags(r) and int(r.get("at_seq", 0)) > last_attack for r in rebuttals
            )
            if cfg["require_rebuttal"] and not rebutted:
                return None
            survivors.append(hid)
        reason = "survivors_withstood_suite" if survivors else "all_hypotheses_falsified"
        payload = {
            "surviving_hypothesis_ids": survivors,
            "falsified_hypothesis_ids": falsified,
            "candidate_ids": sorted(mapping(ctx.state, "candidates")),
        }
        cand_ids = payload["candidate_ids"]
        follow = (
            (
                propose(
                    "evaluation.request",
                    {"category": "artifact", "candidate_ids": cand_ids},
                    "Adversarial suite finished; verify surviving candidates independently",
                    event,
                ),
            )
            if cand_ids
            else ()
        )
        return reason, payload, follow


class SynthesisPlugin(InteractionProtocolBase):
    """Synthesis: a combined candidate citing its parents; done once a synthesis cites them.

    A synthesis is a candidate revision published with `parent_candidate_ids` (validated by the
    bus to exist). It completes the phase when it cites at least `min_parents` candidates by
    at least two distinct authors, and every id in `required_parents` if configured.
    """

    plugin_id = "synthesis"
    schema_properties: ClassVar[Mapping[str, Any]] = {
        "min_parents": {"type": "integer", "minimum": 1},
        "required_parents": {"type": "array"},
        "synthesizer": {"type": "string"},
    }
    trigger_events = frozenset({"candidate.published"})

    def resolve_config(self, state: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
        _ = state
        required = config.get("required_parents") or ()
        raw_synth = config.get("synthesizer")
        synthesizer = (
            str(raw_synth).strip() if raw_synth is not None and str(raw_synth).strip() else None
        )
        return {
            "min_parents": int(config.get("min_parents", 2)),
            "required_parents": sorted(str(c) for c in required),
            "synthesizer": synthesizer,
        }

    def on_activate(self, ctx: PluginContext, config: Mapping[str, Any]) -> Effects:
        self._configs[ctx.run_id] = self.resolve_config(ctx.state, config)
        self._exit_emitted[ctx.run_id] = False
        aim = str(ctx.state.get("aim") or "the run objective")
        cfg = self._configs[ctx.run_id]
        synthesizer = cfg.get("synthesizer")
        targets = (
            [synthesizer]
            if synthesizer is not None and synthesizer in active_agents(ctx.state)
            else list(active_agents(ctx.state))
        )
        out: list[Effect] = []
        for agent_id in targets:
            text = self.directive_for_run(ctx.run_id, agent_id, aim, cfg)
            out.append(
                AgentDirective(
                    to=AgentId(agent_id),
                    text=f"[interaction: {self.id}] {text}",
                    metadata={"protocol": self.id, "phase": "activate"},
                )
            )
        return tuple(out)

    def directive(self, agent_id: str, aim: str, cfg: Mapping[str, Any]) -> str:
        return self.directive_for_run(RunId("<RUN_ID>"), agent_id, aim, cfg)

    def directive_for_run(
        self, run_id: RunId, agent_id: str, aim: str, cfg: Mapping[str, Any]
    ) -> str:
        run = str(run_id)
        need = cfg["required_parents"] or f"at least {cfg['min_parents']} peer candidates"
        return (
            f"Synthesize a combined solution for '{aim}' from {need}. "
            "Execute via your shell/bash tool (do NOT just print commands as text): "
            f"`swarmh candidate.publish --run {run} --candidate-id cand-{agent_id}-synth "
            '--parent-candidate-ids \'["<ID1>","<ID2>"]\' --summary "..."` '
            "citing every candidate you drew on."
        )

    def brief_for(
        self, ctx: PluginContext, agent_id: str, config: Mapping[str, Any]
    ) -> dict[str, Any]:
        cfg = self._configs.get(ctx.run_id) or self.resolve_config(ctx.state, config)
        synthesizer = cfg.get("synthesizer")
        cands = mapping(ctx.state, "candidates")
        available = sorted(str(cid) for cid in cands)
        if synthesizer is not None and agent_id != synthesizer:
            lines = [
                f"Phase: synthesis (designated synthesizer: '{synthesizer}').",
                f"Stand by while '{synthesizer}' integrates the subtask candidates into a final "
                "synthesis. End your turn unless asked for clarification.",
            ]
            return {
                "protocol": self.id,
                "required_outputs": [],
                "text": "\n".join(lines),
            }
        need = cfg["required_parents"] or f"at least {cfg['min_parents']} candidates"
        lines = [
            f"Phase: synthesis (available candidates: {', '.join(available) or 'none'}).",
            f"Integrate the deliverables from {need} into a unified final candidate.",
            f"Required tool: `candidate_publish` (id `cand-{agent_id}-synth`, "
            "pass `parent_candidate_ids` citing every parent drawn on).",
            "Read child/peer candidates via `run_snapshot`, publish your synthesis, "
            "then end your turn.",
        ]
        return {
            "protocol": self.id,
            "required_outputs": ["candidate_publish (with parent_candidate_ids)"],
            "text": "\n".join(lines),
        }

    def evaluate(self, ctx: PluginContext, event: Event, cfg: Mapping[str, Any]) -> Outcome | None:
        cands = mapping(ctx.state, "candidates")
        cid = str(event.payload.get("candidate_id"))
        rec = cands.get(cid)
        if not isinstance(rec, Mapping):
            return None
        synthesizer = cfg.get("synthesizer")
        if synthesizer is not None and str(rec.get("author_id")) != synthesizer:
            return None
        revisions = rec.get("revisions") or ()
        current = revisions[-1] if revisions else {}
        parents = sorted(str(p) for p in current.get("parent_candidate_ids", ()))
        if len(parents) < int(cfg["min_parents"]):
            return None
        if not set(cfg["required_parents"]) <= set(parents):
            return None
        if any(p not in cands for p in parents):
            return None
        authors = {
            str(cands[p].get("author_id")) for p in parents if isinstance(cands.get(p), Mapping)
        }
        if synthesizer is None and int(cfg["min_parents"]) >= 2 and len(authors) < 2:
            return None
        payload = {
            "candidate_id": cid,
            "revision": int(rec.get("current_revision", 1)),
            "parent_candidate_ids": parents,
            "parent_authors": sorted(authors),
        }
        follow = propose(
            "evaluation.request",
            {"category": "artifact", "candidate_ids": [cid]},
            f"Synthesis '{cid}' combines {parents}",
            event,
        )
        return "synthesis_incorporates_cited_parents", payload, (follow,)


__all__ = ["AdversarialReasoningPlugin", "NegotiationPlugin", "SynthesisPlugin"]
