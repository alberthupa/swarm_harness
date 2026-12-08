"""Process diagnostic plugins (M9-T4, arch_summary.md §9, §12.3).

Diagnostics run out-of-band on the trace: they read events plus the read-only state view and
only ever `Emit(diagnostic.raised{diagnostic, kind, severity, subject, evidence,
suggested_primitive})`. They never act. The suggested primitive is the arch §12.3 adaptive
trigger, for a control policy to adopt (or not) under the authority guard.

Each diagnostic raises once per subject. A `diagnostic.raised` event already in the log marks
its subject as raised, so replaying a run after a restart never raises twice.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, ClassVar

from swarm_harness.core.domain import (
    Done,
    Effect,
    Effects,
    Emit,
    Event,
    PluginContext,
    PluginKind,
    RunId,
    resolve_revision_stances,
)

_TOKEN = re.compile(r"[a-z0-9_]+")


def _mapping(state: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    raw = state.get(key)
    return raw if isinstance(raw, Mapping) else {}


def _active(state: Mapping[str, Any]) -> set[str]:
    raw = state.get("active_agents", ())
    return {str(a) for a in raw} if isinstance(raw, (list, tuple)) else set()


def jaccard(a: str, b: str) -> float:
    """Token Jaccard similarity of two texts (pure, deterministic)."""
    ta, tb = set(_TOKEN.findall(a.lower())), set(_TOKEN.findall(b.lower()))
    if not ta and not tb:
        return 1.0
    return len(ta & tb) / len(ta | tb)


def approx_tokens(text: str) -> int:
    return max(1, math.ceil(len(text) / 4)) if text else 0


class DiagnosticBase:
    """Identity, per-run config, and once-per-subject raising for diagnostics."""

    plugin_id: str = ""
    plugin_version: str = "1.0.0"
    defaults: ClassVar[Mapping[str, Any]] = MappingProxyType({})
    trigger_events: frozenset[str] = frozenset()

    def __init__(self) -> None:
        self._configs: dict[RunId, dict[str, Any]] = {}
        self._raised: dict[RunId, set[str]] = {}

    @property
    def id(self) -> str:
        return self.plugin_id

    @property
    def version(self) -> str:
        return self.plugin_version

    @property
    def kind(self) -> PluginKind:
        return PluginKind.DIAGNOSTIC

    @property
    def config_schema(self) -> Mapping[str, Any]:
        types = {bool: "boolean", int: "integer", float: "number"}
        return {
            "type": "object",
            "properties": {k: {"type": types[type(v)]} for k, v in self.defaults.items()},
        }

    def on_activate(self, ctx: PluginContext, config: Mapping[str, Any]) -> Effects:
        self._configs[ctx.run_id] = {**dict(self.defaults), **dict(config)}
        self._raised.setdefault(ctx.run_id, set())
        return ()

    def on_deactivate(self, ctx: PluginContext) -> Effects:
        raised = sorted(self._raised.pop(ctx.run_id, set()))
        self._configs.pop(ctx.run_id, None)
        self.reset(ctx.run_id)
        return (Done(result={"diagnostic": self.id, "raised": raised}),)

    def on_event(self, ctx: PluginContext, event: Event) -> Effects:
        rid = ctx.run_id
        if rid not in self._configs:
            self._configs[rid] = dict(self.defaults)
        raised = self._raised.setdefault(rid, set())
        if event.type == "diagnostic.raised":
            if event.payload.get("diagnostic") == self.id:
                raised.add(str(event.payload.get("subject")))
            return ()
        if self.trigger_events and event.type not in self.trigger_events:
            return ()
        return tuple(self.check(ctx, event, self._configs[rid]))

    def check(self, ctx: PluginContext, event: Event, cfg: Mapping[str, Any]) -> list[Effect]:
        raise NotImplementedError

    def reset(self, run_id: RunId) -> None:
        _ = run_id

    def raise_once(
        self,
        run_id: RunId,
        *,
        kind: str,
        subject: str,
        severity: str,
        evidence: Mapping[str, Any],
        suggested: Mapping[str, Any] | None,
    ) -> list[Effect]:
        raised = self._raised.setdefault(run_id, set())
        if subject in raised:
            return []
        raised.add(subject)
        payload: dict[str, Any] = {
            "diagnostic": self.id,
            "kind": kind,
            "severity": severity,
            "subject": subject,
            "evidence": dict(evidence),
        }
        if suggested is not None:
            payload["suggested_primitive"] = dict(suggested)
        return [Emit(event_type="diagnostic.raised", payload=payload)]

    def clear(self, run_id: RunId, subject: str) -> None:
        self._raised.setdefault(run_id, set()).discard(subject)


class PrematureConvergenceDiagnostic(DiagnosticBase):
    """Groupthink: unanimous early sign-off with zero objections, or near-identical proposals.

    Signals (arch §12.3): (a) a candidate's current revision approved by every other active
    agent within `early_window` events of its first publication, with no objection ever
    raised on it; (b) two candidates by different authors whose summaries have token Jaccard
    similarity >= `similarity_threshold` (or the same tree commit) before any evaluation.
    Trigger: switch to adversarial reasoning.
    """

    plugin_id = "premature_convergence"
    defaults: ClassVar[Mapping[str, Any]] = MappingProxyType(
        {"early_window": 25, "similarity_threshold": 0.85}
    )
    trigger_events = frozenset({"candidate.approved", "candidate.published"})
    _suggest: ClassVar[Mapping[str, Any]] = MappingProxyType(
        {"primitive": "interaction.switch", "params": {"protocol": "adversarial_reasoning"}}
    )

    def check(self, ctx: PluginContext, event: Event, cfg: Mapping[str, Any]) -> list[Effect]:
        cands = _mapping(ctx.state, "candidates")
        if event.type == "candidate.approved":
            cid = str(event.payload.get("candidate_id"))
            cand = cands.get(cid)
            if not isinstance(cand, Mapping):
                return []
            others = _active(ctx.state) - {str(cand.get("author_id"))}
            approvers = set(resolve_revision_stances(cand).approvers)
            if not others or not others <= approvers or cand.get("objections"):
                return []
            revisions = list(cand.get("revisions") or ())
            first_seq = int(revisions[0].get("at_seq", event.seq)) if revisions else event.seq
            span = event.seq - first_seq
            if span > int(cfg["early_window"]):
                return []
            return self.raise_once(
                ctx.run_id,
                kind="unanimous_zero_objection",
                subject=f"candidate:{cid}",
                severity="warning",
                evidence={
                    "candidate_id": cid,
                    "approvers": sorted(approvers),
                    "objections": 0,
                    "seq_span": span,
                },
                suggested=self._suggest,
            )
        if _mapping(ctx.state, "evaluations"):
            return []
        out: list[Effect] = []
        threshold = float(cfg["similarity_threshold"])
        items = sorted((str(c), r) for c, r in cands.items() if isinstance(r, Mapping))
        for i, (ca, ra) in enumerate(items):
            for cb, rb in items[i + 1 :]:
                if ra.get("author_id") == rb.get("author_id"):
                    continue
                same_commit = bool(ra.get("tree_commit")) and ra.get("tree_commit") == rb.get(
                    "tree_commit"
                )
                sim = (
                    1.0
                    if same_commit
                    else jaccard(str(ra.get("summary", "")), str(rb.get("summary", "")))
                )
                if sim >= threshold:
                    out += self.raise_once(
                        ctx.run_id,
                        kind="pairwise_similarity",
                        subject=f"pair:{ca}|{cb}",
                        severity="warning",
                        evidence={
                            "candidates": [ca, cb],
                            "similarity": round(sim, 4),
                            "same_commit": same_commit,
                        },
                        suggested=self._suggest,
                    )
        return out


class MinorityNeglectDiagnostic(DiagnosticBase):
    """A hypothesis with supporting evidence is dismissed without falsifying evidence.

    Support: evidence recorded on the hypothesis, or a `topic=evidence|support` post tagged
    with it. Falsification: a `topic=falsification|counterexample` post tagged with it before
    the dismissal. Trigger: `hypothesis.reopen`. A reopen clears the subject.
    """

    plugin_id = "minority_neglect"
    trigger_events = frozenset({"hypothesis.dismissed", "hypothesis.reopened"})

    def check(self, ctx: PluginContext, event: Event, cfg: Mapping[str, Any]) -> list[Effect]:
        hid = str(event.payload.get("hypothesis_id"))
        if event.type == "hypothesis.reopened":
            self.clear(ctx.run_id, f"hypothesis:{hid}")
            return []
        hyp = _mapping(ctx.state, "hypotheses").get(hid)
        if not isinstance(hyp, Mapping):
            return []
        raw_posts = ctx.state.get("posts", ())
        posts = (
            [p for p in raw_posts if isinstance(p, Mapping)]
            if isinstance(raw_posts, (list, tuple))
            else []
        )

        def tagged(topics: set[str]) -> list[str]:
            return [
                str(p.get("post_id"))
                for p in posts
                if str(p.get("topic")) in topics
                and hid in {str(t) for t in p.get("tags", ())}
                and int(p.get("at_seq", 0)) < event.seq
            ]

        support = [*(str(e) for e in hyp.get("evidence", ())), *tagged({"evidence", "support"})]
        falsifiers = tagged({"falsification", "counterexample"})
        if not support or falsifiers:
            return []
        return self.raise_once(
            ctx.run_id,
            kind="dismissed_without_falsification",
            subject=f"hypothesis:{hid}",
            severity="warning",
            evidence={
                "hypothesis_id": hid,
                "author_id": hyp.get("author_id"),
                "supporting_evidence": support,
                "dismissed_by": event.payload.get("dismissed_by_id"),
                "reason": event.payload.get("reason"),
            },
            suggested={
                "primitive": "hypothesis.reopen",
                "params": {
                    "hypothesis_id": hid,
                    "reason": "Dismissed despite supporting evidence and no falsification",
                },
            },
        )


def _best_composite(payload: Mapping[str, Any]) -> float | None:
    artifact = payload.get("artifact")
    scores = artifact.get("scores") if isinstance(artifact, Mapping) else None
    if not isinstance(scores, Mapping):
        return None
    vals = [
        float(v["composite"]) if isinstance(v, Mapping) else float(v)
        for v in scores.values()
        if (isinstance(v, Mapping) and isinstance(v.get("composite"), (int, float)))
        or (isinstance(v, (int, float)) and not isinstance(v, bool))
    ]
    return max(vals) if vals else None


class StagnationDiagnostic(DiagnosticBase):
    """K evaluations with a negligible best-score gain, or repeated identical revisions.

    Signals (arch §12.3): (a) the best composite score seen after the last `window`
    evaluations improved by less than `epsilon` over the best before them; (b) a candidate
    republished `repeat_limit` times in a row with the same tree commit (or summary).
    Trigger: escalate (fork or reconfigure are the alternatives a policy may prefer).
    """

    plugin_id = "stagnation"
    defaults: ClassVar[Mapping[str, Any]] = MappingProxyType(
        {"window": 3, "epsilon": 0.01, "repeat_limit": 3}
    )
    trigger_events = frozenset({"evaluation.completed", "candidate.published"})

    def __init__(self) -> None:
        super().__init__()
        self._best: dict[RunId, list[float]] = {}
        self._repeats: dict[RunId, dict[str, tuple[str, int]]] = {}

    def reset(self, run_id: RunId) -> None:
        self._best.pop(run_id, None)
        self._repeats.pop(run_id, None)

    def check(self, ctx: PluginContext, event: Event, cfg: Mapping[str, Any]) -> list[Effect]:
        rid = ctx.run_id
        if event.type == "evaluation.completed":
            score = _best_composite(event.payload)
            if score is None:
                return []
            history = self._best.setdefault(rid, [])
            history.append(max(score, history[-1]) if history else score)
            window = int(cfg["window"])
            if len(history) <= window:
                return []
            gain = history[-1] - history[-1 - window]
            if gain >= float(cfg["epsilon"]):
                self.clear(rid, "best_score")
                return []
            return self.raise_once(
                rid,
                kind="flat_best_score",
                subject="best_score",
                severity="warning",
                evidence={
                    "window": window,
                    "gain": round(gain, 6),
                    "best_scores": [round(v, 6) for v in history[-1 - window :]],
                },
                suggested={
                    "primitive": "escalate",
                    "params": {"reason": f"Best score flat over {window} evaluations"},
                },
            )
        cid = str(event.payload.get("candidate_id"))
        fingerprint = str(event.payload.get("tree_commit") or event.payload.get("summary", ""))
        repeats = self._repeats.setdefault(rid, {})
        prev = repeats.get(cid)
        count = prev[1] + 1 if prev is not None and prev[0] == fingerprint else 0
        repeats[cid] = (fingerprint, count)
        if count < int(cfg["repeat_limit"]):
            if count == 0:
                self.clear(rid, f"repeats:{cid}")
            return []
        return self.raise_once(
            rid,
            kind="repeated_revisions",
            subject=f"repeats:{cid}",
            severity="warning",
            evidence={"candidate_id": cid, "identical_republications": count},
            suggested={
                "primitive": "escalate",
                "params": {"reason": f"Candidate '{cid}' republished unchanged {count} times"},
            },
        )


class ExcessiveCommunicationDiagnostic(DiagnosticBase):
    """Chatter: message tokens far exceed artifact and verification work.

    Tokens (about 4 characters each) of `message.sent` bodies and non-artifact blackboard posts,
    over work events (`candidate.published`, `evaluation.completed`, `tree.committed`,
    `tree.merged`). Raised when tokens >= `min_tokens` and tokens per work event exceed
    `tokens_per_work_event`; it re-arms once the ratio falls below half of that.
    Trigger: switch to competition (isolated worktrees, no chatter).
    """

    plugin_id = "excessive_communication"
    defaults: ClassVar[Mapping[str, Any]] = MappingProxyType(
        {"min_tokens": 2000, "tokens_per_work_event": 400}
    )
    _work = frozenset(
        {"candidate.published", "evaluation.completed", "tree.committed", "tree.merged"}
    )
    trigger_events = frozenset({"message.sent", "blackboard.posted"}) | _work

    def __init__(self) -> None:
        super().__init__()
        self._tokens: dict[RunId, int] = {}
        self._work_events: dict[RunId, int] = {}

    def reset(self, run_id: RunId) -> None:
        self._tokens.pop(run_id, None)
        self._work_events.pop(run_id, None)

    def check(self, ctx: PluginContext, event: Event, cfg: Mapping[str, Any]) -> list[Effect]:
        rid = ctx.run_id
        if event.type in self._work:
            self._work_events[rid] = self._work_events.get(rid, 0) + 1
        elif event.type == "message.sent" or event.payload.get("topic") not in {
            "artifact",
            "candidate",
        }:
            self._tokens[rid] = self._tokens.get(rid, 0) + approx_tokens(
                str(event.payload.get("body", ""))
            )
        tokens = self._tokens.get(rid, 0)
        work = self._work_events.get(rid, 0)
        ratio = tokens / max(1, work)
        limit = float(cfg["tokens_per_work_event"])
        if ratio < limit / 2:
            self.clear(rid, "chatter")
        if tokens < int(cfg["min_tokens"]) or ratio <= limit:
            return []
        return self.raise_once(
            rid,
            kind="excessive_communication",
            subject="chatter",
            severity="info" if ratio < 2 * limit else "warning",
            evidence={
                "message_tokens": tokens,
                "work_events": work,
                "tokens_per_work_event": round(ratio, 2),
            },
            suggested={"primitive": "interaction.switch", "params": {"protocol": "competition"}},
        )


def create_builtin_diagnostic_plugins() -> tuple[DiagnosticBase, ...]:
    """The four arch §12.3 process diagnostics."""
    return (
        PrematureConvergenceDiagnostic(),
        MinorityNeglectDiagnostic(),
        StagnationDiagnostic(),
        ExcessiveCommunicationDiagnostic(),
    )


__all__ = [
    "DiagnosticBase",
    "ExcessiveCommunicationDiagnostic",
    "MinorityNeglectDiagnostic",
    "PrematureConvergenceDiagnostic",
    "StagnationDiagnostic",
    "approx_tokens",
    "create_builtin_diagnostic_plugins",
    "jaccard",
]
