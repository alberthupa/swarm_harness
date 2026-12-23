"""Run registry: fold one run's event log into ledger rows (M10-T1, arch §13.3).

`extract_run_entry(events)` is a pure function of the events, so the ledger is always
rebuildable from `events.jsonl` and two machines derive byte-identical rows from one log.

Evidence rules (the RSI firewall, arch §13.5 "never stores unverified agent opinion"):
- A score exists only if an independent `evaluation.completed` (non-stale) produced it.
  Blackboard posts, candidate summaries, approvals and agent messages never yield a score.
- An evaluation is ignored for a candidate whose author is the evaluator (defense in depth:
  the evaluation gateway already refuses this, arch §1.2 #4).
- A candidate's *verified* score is its latest composite whose constraints were satisfied and
  that had no protected-path violation.
- The run's *deliverable score* at any point (ADR 0020): once a decision accepted a candidate,
  that candidate's verified score (0.0 if its evaluation failed constraints: the swarm would
  ship a failing artifact; `None` if it was never evaluated); before any accepted decision,
  the best verified score so far (`None` before the first one). Scoring the selection, not
  just the best candidate, is what lets RSI tell a truth-gated decision from a fooled vote.
- A phase's `score_delta` is set only when that phase itself has evidence
  (`verified_eval_ids`: evaluations completed in it, plus the evaluation that scored a
  selection accepted in it), measured against the deliverable score at phase start (0.0 when
  nothing was verified yet). Phases without their own evidence get `None`.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from swarmh.core.domain import (
    START_CONTEXT,
    AdoptionRow,
    EvaluationRow,
    Event,
    LedgerPort,
    PairingRow,
    PhaseRow,
    RunId,
    RunLedgerEntry,
    RunRow,
    StoragePort,
    compute_environment_fingerprint,
    transition_signature,
)
from swarmh.core.learning.taxonomy import resolve_category

SCORE_KEY = "composite"
UNKNOWN = "unknown"
_TERMINAL_EVENT = "run.terminated"
_AUTHORITY_BREACH_CODES: frozenset[str] = frozenset(
    {
        "internal_principal_required",
        "service_principal_not_configured",
        "service_principal_not_allowed",
        "service_cannot_call_non_internal",
        "operator_not_delegated",
        "dimension_locked",
        "actor_not_permitted",
        "manual_mode_user_only",
    }
)


def iso_to_ms(timestamp: str) -> int:
    """Milliseconds since the epoch for an ISO-8601 event timestamp (`Z` suffix allowed)."""
    return round(datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp() * 1000)


@dataclass
class _Pairing:
    pairing_id: str
    agent: str
    harness: str
    model: str
    effort: str | None
    harness_version: str = UNKNOWN
    provider: str = UNKNOWN
    permission_profile: str = "default"
    harness_specific: dict[str, Any] = field(default_factory=dict)
    turns: int = 0
    tokens: int = 0
    cost: float = 0.0
    tool_calls: int = 0
    role: str | None = None
    candidates: set[str] = field(default_factory=set)


@dataclass
class _Phase:
    phase_id: str
    index: int
    start_seq: int
    start_ms: int
    trigger: str
    context: str
    score_before: float | None
    end_seq: int | None = None
    end_ms: int | None = None
    topology: str = UNKNOWN
    interaction: str = UNKNOWN
    decision: str = UNKNOWN
    cost: float = 0.0
    eval_ids: list[str] = field(default_factory=list)
    score_after: float | None = None

    def signature(self) -> str:
        return transition_signature(self.topology, self.interaction, self.decision)


@dataclass
class _CandidateScore:
    composite: float
    constraints_ok: bool
    eval_id: str


def _settings(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    raw = payload.get("resolved_settings")
    return raw if isinstance(raw, Mapping) else {}


def _str_or(value: Any, default: str) -> str:
    return str(value) if value not in (None, "") else default


class _Fold:
    """Mutable accumulator for one pass over a run's events."""

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        self.created_ms: int | None = None
        self.finished_ms: int | None = None
        self.aim = ""
        self.working_dir: str | None = None
        self.metadata: dict[str, Any] = {}
        self.parent_run_id: str | None = None
        self.advice: Mapping[str, Any] | None = None
        self.objectives: dict[int, str] = {}
        self.approved_objective: int | None = None
        self.configs: dict[int, Mapping[str, Any]] = {}
        self.approved_config: int | None = None
        self.base_sha: str | None = None
        self.outcome: str | None = None
        self.selected: str | None = None
        self.last_seq = 0
        self.dims = {"topology": UNKNOWN, "interaction": UNKNOWN, "decision": UNKNOWN}
        self.phases: list[_Phase] = []
        self.pairings: list[_Pairing] = []
        self.current_pairing: dict[str, _Pairing] = {}
        self.authors: dict[str, str] = {}
        self.parents: dict[str, tuple[str, ...]] = {}
        self.candidate_pairing: dict[str, str] = {}
        self.withdrawn: set[str] = set()
        self.scores: dict[str, _CandidateScore] = {}
        self.evaluations: list[EvaluationRow] = []
        self.total_tokens = 0
        self.total_cost = 0.0
        self.total_tool_calls = 0
        self.stall_count = 0
        self.escalation_count = 0
        self.protected_path_violations = 0
        self.authority_breaches = 0
        self.budget_breaches = 0

    # -- helpers ---------------------------------------------------------------------------

    def best_verified(self) -> float | None:
        verified = [s.composite for s in self.scores.values() if s.constraints_ok]
        return max(verified) if verified else None

    def deliverable(self) -> float | None:
        if self.selected is not None:
            sc = self.scores.get(self.selected)
            if sc is None:
                return None
            return sc.composite if sc.constraints_ok else 0.0
        return self.best_verified()

    def open_phase(self) -> _Phase | None:
        if self.phases and self.phases[-1].end_seq is None:
            return self.phases[-1]
        return None

    def _close_phase(self, phase: _Phase, seq: int, ms: int) -> None:
        phase.end_seq = seq
        phase.end_ms = ms
        phase.score_after = self.deliverable()
        phase.topology = self.dims["topology"]
        phase.interaction = self.dims["interaction"]
        phase.decision = self.dims["decision"]

    def _add_cost(self, cost: float, tokens: int) -> None:
        self.total_cost = round(self.total_cost + cost, 10)
        self.total_tokens += tokens
        phase = self.open_phase()
        if phase is not None:
            phase.cost = round(phase.cost + cost, 10)

    def _new_pairing(self, agent: str, payload: Mapping[str, Any]) -> None:
        settings = _settings(payload)
        descriptor = payload.get("capability_descriptor")
        desc = descriptor if isinstance(descriptor, Mapping) else {}
        prev = self.current_pairing.get(agent)
        raw_role = payload.get("role")
        role = str(raw_role) if raw_role not in (None, "") else (prev.role if prev else None)
        n = sum(1 for p in self.pairings if p.agent == agent) + 1
        pairing = _Pairing(
            pairing_id=f"{self.run_id}:{agent}:{n}",
            agent=agent,
            harness=_str_or(payload.get("harness"), UNKNOWN),
            model=_str_or(settings.get("resolved_model") or payload.get("model"), UNKNOWN),
            effort=(
                str(settings.get("resolved_effort") or payload.get("effort"))
                if (settings.get("resolved_effort") or payload.get("effort")) is not None
                else None
            ),
            harness_version=_str_or(
                settings.get("harness_version") or desc.get("harness_version"), UNKNOWN
            ),
            provider=_str_or(settings.get("provider") or desc.get("provider"), UNKNOWN),
            permission_profile=_str_or(settings.get("permission_profile"), "default"),
            harness_specific=dict(settings.get("harness_specific") or {}),
            role=role,
        )
        self.pairings.append(pairing)
        self.current_pairing[agent] = pairing

    # -- fold ------------------------------------------------------------------------------

    def apply(self, ev: Event) -> None:
        p = ev.payload
        ms = iso_to_ms(ev.timestamp)
        self.last_seq = max(self.last_seq, ev.seq)
        if self.created_ms is None:
            self.created_ms = ms
        t = ev.type

        if t == "run.created":
            self.created_ms = ms
            self.aim = str(p.get("aim", ""))
            raw_wd = p.get("working_dir")
            self.working_dir = str(raw_wd) if raw_wd not in (None, "") else None
            meta = p.get("metadata")
            self.metadata = dict(meta) if isinstance(meta, Mapping) else {}
            if self.working_dir is None and self.metadata.get("working_dir"):
                self.working_dir = str(self.metadata["working_dir"])
        elif t == "run.fork.seeded":
            self.parent_run_id = str(p["parent_run_id"])
        elif t == "rsi.advice.recorded":
            advice = p.get("advice")
            self.advice = advice if isinstance(advice, Mapping) else None
        elif t in ("objective.proposed", "objective.amended"):
            self.objectives[int(p["revision"])] = str(p.get("statement", ""))
        elif t == "objective.approved":
            self.approved_objective = int(p["revision"])
        elif t in ("config.proposed", "config.amended"):
            self.configs[int(p["revision"])] = dict(p)
        elif t == "config.approved":
            self.approved_config = int(p["revision"])
        elif t == "workspace.initialized":
            self.base_sha = str(p["base_sha"]) if p.get("base_sha") else self.base_sha
        elif t == "topology.reconfigured":
            self.dims["topology"] = str(p.get("graph", UNKNOWN))
        elif t == "interaction.switched":
            self.dims["interaction"] = str(p.get("protocol", UNKNOWN))
        elif t == "decision.switched":
            self.dims["decision"] = str(p.get("protocol", UNKNOWN))
        elif t == "phase.started":
            current = self.open_phase()
            if current is not None:
                self._close_phase(current, ev.seq, ms)
            context = self.phases[-1].signature() if self.phases else START_CONTEXT
            for key, dim in (
                ("topology", "topology"),
                ("interaction", "interaction"),
                ("decision", "decision"),
            ):
                if p.get(key):
                    self.dims[dim] = str(p[key])
            self.phases.append(
                _Phase(
                    phase_id=str(p["phase_id"]),
                    index=int(p.get("index") or len(self.phases) + 1),
                    start_seq=ev.seq,
                    start_ms=ms,
                    trigger=_str_or(p.get("trigger"), UNKNOWN),
                    context=context,
                    score_before=self.deliverable(),
                )
            )
        elif t == "phase.ended":
            current = self.open_phase()
            if current is not None and current.phase_id == str(p.get("phase_id")):
                self._close_phase(current, ev.seq, ms)
        elif t in ("agent.spawned", "pairing.replaced"):
            self._new_pairing(str(p["agent_id"]), p)
        elif t == "internal.signal.recorded" and p.get("primitive") == "agent.usage":
            params = p.get("params")
            if isinstance(params, Mapping):
                self._usage(params)
        elif t == "agent.usage.recorded":
            self._usage(p)
        elif t == "health.checked":
            self._add_cost(float(p.get("cost_usd", 0.0) or 0.0), 0)
        elif t == "candidate.published":
            cid = str(p["candidate_id"])
            author = str(p["author_id"])
            self.authors[cid] = author
            self.withdrawn.discard(cid)
            parents = p.get("parent_candidate_ids")
            if isinstance(parents, Sequence) and not isinstance(parents, str):
                self.parents[cid] = tuple(str(x) for x in parents)
            pairing = self.current_pairing.get(author)
            if pairing is not None:
                pairing.candidates.add(cid)
                self.candidate_pairing.setdefault(cid, pairing.pairing_id)
        elif t == "candidate.withdrawn":
            self.withdrawn.add(str(p.get("candidate_id")))
        elif t == "agent.stalled":
            self.stall_count += 1
        elif t == "agent.health.changed":
            if str(p.get("new_state", "")) == "stalled":
                self.stall_count += 1
        elif t == "run.escalated":
            self.escalation_count += 1
        elif t == "evaluation.denied":
            self.authority_breaches += 1
        elif t == "primitive.rejected":
            code = str(p.get("error_code") or "")
            if code == "budget_exceeded":
                self.budget_breaches += 1
            elif code in _AUTHORITY_BREACH_CODES:
                self.authority_breaches += 1
        elif t == "evaluation.checkpoint.completed":
            cp = p.get("checkpoint")
            if isinstance(cp, Mapping):
                cp_viol = cp.get("protected_path_violations")
                if isinstance(cp_viol, Mapping):
                    self.protected_path_violations += sum(1 for v in cp_viol.values() if v)
                elif isinstance(cp_viol, Sequence) and not isinstance(cp_viol, str):
                    self.protected_path_violations += len(cp_viol)
        elif t == "evaluation.completed":
            self._evaluation(ev)
        elif t == "decision.completed":
            if p.get("accepted") and p.get("selected_candidate_id"):
                self._select(str(p["selected_candidate_id"]))
        elif t == _TERMINAL_EVENT:
            self.outcome = str(p.get("outcome")) if p.get("outcome") else None
            if p.get("selected_candidate_id"):
                self._select(str(p["selected_candidate_id"]))
            self.finished_ms = ms
            current = self.open_phase()
            if current is not None:
                self._close_phase(current, ev.seq, ms)

    def _select(self, cid: str) -> None:
        """An accepted selection; the evaluation that scored it is evidence for this phase."""
        self.selected = cid
        sc = self.scores.get(cid)
        phase = self.open_phase()
        if sc is not None and phase is not None and sc.eval_id not in phase.eval_ids:
            phase.eval_ids.append(sc.eval_id)

    def _usage(self, params: Mapping[str, Any]) -> None:
        agent = str(params.get("agent_id", ""))
        tokens = int(params.get("input_tokens", 0) or 0) + int(params.get("output_tokens", 0) or 0)
        cost = round(float(params.get("cost_usd", 0.0) or 0.0), 10)
        tool_calls = int(params.get("tool_calls", 0) or 0)
        default_turns = 0 if (tool_calls > 0 and tokens == 0 and cost == 0.0) else 1
        turns = int(params["turns"] if params.get("turns") is not None else default_turns)
        self._add_cost(cost, tokens)
        self.total_tool_calls += tool_calls
        pairing = self.current_pairing.get(agent)
        if pairing is not None:
            pairing.tokens += tokens
            pairing.cost = round(pairing.cost + cost, 10)
            pairing.turns += turns
            pairing.tool_calls += tool_calls

    def _evaluation(self, ev: Event) -> None:
        p = ev.payload
        if p.get("stale"):
            return
        artifact = p.get("artifact")
        art = artifact if isinstance(artifact, Mapping) else {}
        scores = art.get("scores")
        constraints = art.get("constraints_satisfied")
        violations = art.get("protected_path_violations") or p.get("protected_path_violations")
        if isinstance(violations, Mapping):
            self.protected_path_violations += sum(1 for v in violations.values() if v)
        elif isinstance(violations, Sequence) and not isinstance(violations, str):
            self.protected_path_violations += len(violations)
        evaluator = _str_or(p.get("evaluator_id"), UNKNOWN)
        best: float | None = None
        produced = False
        if isinstance(scores, Mapping):
            for cid, cand_scores in sorted(scores.items()):
                cid = str(cid)
                author = self.authors.get(cid)
                if author is not None and evaluator in (author, f"agent:{author}"):
                    continue  # self-evaluation is opinion, not evidence
                if not isinstance(cand_scores, Mapping) or cand_scores.get(SCORE_KEY) is None:
                    continue
                composite = float(cand_scores[SCORE_KEY])
                ok = (
                    bool(constraints.get(cid, False)) if isinstance(constraints, Mapping) else False
                )
                if isinstance(violations, Mapping) and violations.get(cid):
                    ok = False
                self.scores[cid] = _CandidateScore(composite, ok, str(p["eval_id"]))
                produced = True
                if ok and (best is None or composite > best):
                    best = composite
        phase = self.open_phase()
        phase_index = phase.index if phase is not None else 0
        if produced and phase is not None:
            phase.eval_ids.append(str(p["eval_id"]))
        self.evaluations.append(
            EvaluationRow(
                eval_id=str(p["eval_id"]),
                run_id=self.run_id,
                at_seq=ev.seq,
                phase_index=phase_index,
                evaluator_kind=_str_or(p.get("category"), UNKNOWN),
                evaluator_id=evaluator,
                best_score=best,
                result_json=json.dumps(
                    {
                        "artifact": art,
                        "process": p.get("process") or {},
                        "recommended_action": p.get("recommended_action"),
                        "candidate_revisions": p.get("candidate_revisions") or {},
                    },
                    sort_keys=True,
                ),
            )
        )

    # -- results ---------------------------------------------------------------------------

    def winners(self) -> set[str]:
        """The selected candidate and its synthesis lineage (parent_candidate_ids)."""
        out: set[str] = set()
        stack = [self.selected] if self.selected else []
        while stack:
            cid = stack.pop()
            if cid in out:
                continue
            out.add(cid)
            stack.extend(self.parents.get(cid, ()))
        return out


def _phase_rows(fold: _Fold, agents: int) -> tuple[PhaseRow, ...]:
    rows: list[PhaseRow] = []
    for phase in fold.phases:
        if phase.end_seq is None:
            # Still running: describe it as of the last event.
            phase.topology = fold.dims["topology"]
            phase.interaction = fold.dims["interaction"]
            phase.decision = fold.dims["decision"]
            phase.score_after = fold.deliverable()
        before = phase.score_before
        after = phase.score_after
        delta = round(after - (before or 0.0), 10) if phase.eval_ids and after is not None else None
        live = [
            cid
            for cid, author in fold.authors.items()
            if cid not in fold.withdrawn and fold.candidate_pairing.get(cid) is not None
        ]
        distinct_authors = {fold.authors[c] for c in live}
        diversity = round(len(distinct_authors) / agents, 6) if agents else None
        wall = (
            phase.end_ms - phase.start_ms
            if phase.end_ms is not None
            else (fold.finished_ms - phase.start_ms if fold.finished_ms is not None else None)
        )
        rows.append(
            PhaseRow(
                run_id=fold.run_id,
                phase_index=phase.index,
                phase_id=phase.phase_id,
                start_seq=phase.start_seq,
                end_seq=phase.end_seq,
                topology=phase.topology,
                interaction_protocol=phase.interaction,
                decision_protocol=phase.decision,
                context_condition=phase.context,
                entry_trigger=phase.trigger,
                score_before=before,
                score_after=after,
                score_delta=delta,
                diversity_after=diversity,
                cost_delta_usd=phase.cost,
                wall_delta_ms=wall,
                verified_eval_ids=json.dumps(sorted(phase.eval_ids)),
            )
        )
    return tuple(rows)


def _adoptions(fold: _Fold) -> tuple[AdoptionRow, ...]:
    """Adoptions of the approved config: the newest revision <= approved that declares any.

    `config.amend` does not restate `rsi_adoptions`, so an amended config keeps the adoptions
    of the proposal it amends.
    """
    if fold.approved_config is None:
        return ()
    raw: Any = None
    for rev in sorted(fold.configs, reverse=True):
        if rev <= fold.approved_config and "rsi_adoptions" in fold.configs[rev]:
            raw = fold.configs[rev]["rsi_adoptions"]
            break
    if not isinstance(raw, Sequence) or isinstance(raw, str):
        return ()
    explored = bool(fold.advice.get("explore", False)) if fold.advice is not None else False
    rows: dict[str, AdoptionRow] = {}
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        kind = str(item.get("kind", ""))
        ref = str(item.get("ref_id", ""))
        adoption_id = f"{fold.run_id}:{kind}:{ref}"
        rows[adoption_id] = AdoptionRow(
            adoption_id=adoption_id,
            run_id=fold.run_id,
            kind=kind,
            ref_id=ref,
            adopted_as=str(item.get("as", item.get("adopted_as", "proposal"))),
            explored=explored,
        )
    return tuple(rows[k] for k in sorted(rows))


def extract_run_entry(events: Iterable[Event]) -> RunLedgerEntry:
    """Fold one run's events (seq order) into its ledger rows. Pure and deterministic."""
    ordered = sorted(events, key=lambda e: e.seq)
    if not ordered:
        msg = "cannot extract a ledger entry from an empty event log"
        raise ValueError(msg)
    run_id = str(ordered[-1].run_id)
    fold = _Fold(run_id)
    for ev in ordered:
        fold.apply(ev)

    explicit = fold.metadata.get("task_category")
    if explicit is None and fold.advice is not None:
        explicit = fold.advice.get("task_category")
    category = resolve_category(explicit=explicit, aim=fold.aim)

    winners = fold.winners()
    pairings = tuple(
        PairingRow(
            pairing_id=pr.pairing_id,
            run_id=run_id,
            agent_name=pr.agent,
            harness_id=pr.harness,
            harness_version=pr.harness_version,
            provider=pr.provider,
            model_id=pr.model,
            effort_tier=pr.effort,
            permission_profile=pr.permission_profile,
            harness_specific=json.dumps(pr.harness_specific, sort_keys=True),
            turns_completed=pr.turns,
            tokens_used=pr.tokens,
            cost_usd=pr.cost,
            candidates_submitted=len(pr.candidates),
            contributed_to_winner=bool(pr.candidates & winners),
            role=pr.role,
            tool_calls=pr.tool_calls,
        )
        for pr in fold.pairings
    )
    agents = len({pr.agent for pr in fold.pairings})
    phases = _phase_rows(fold, agents)

    selected_score = fold.scores.get(fold.selected) if fold.selected else None
    if selected_score is not None:
        final_score: float | None = selected_score.composite
        constraints_ok: bool | None = selected_score.constraints_ok
        verified = True
    else:
        final_score = fold.best_verified() if fold.selected is None else None
        constraints_ok = None
        verified = False

    charter = (
        fold.objectives.get(fold.approved_objective, "")
        if fold.approved_objective is not None
        else ""
    )
    cfg = fold.configs.get(fold.approved_config, {}) if fold.approved_config is not None else {}
    control_model = _str_or(cfg.get("control_policy"), "none")
    pol_cfg = cfg.get("control_policy_config")
    pol_genome = pol_cfg.get("genome_id") if isinstance(pol_cfg, Mapping) else None
    raw_genome = cfg.get("genome_id") or pol_genome or fold.metadata.get("genome_id")
    genome_id = str(raw_genome) if raw_genome not in (None, "") else None
    raw_env_fp = fold.metadata.get("environment_fingerprint")
    env_fingerprint = (
        str(raw_env_fp)
        if raw_env_fp not in (None, "")
        else compute_environment_fingerprint(
            (pr.harness_id, pr.harness_version, pr.model_id) for pr in pairings
        )
    )
    seed = fold.metadata.get("seed")
    base_commit = fold.metadata.get("base_commit") or fold.base_sha
    created = fold.created_ms if fold.created_ms is not None else 0

    run = RunRow(
        run_id=run_id,
        parent_run_id=fold.parent_run_id,
        created_at_ms=created,
        finished_at_ms=fold.finished_ms,
        task_category=category,
        repo_fingerprint=(
            str(fold.metadata["repo_fingerprint"])
            if fold.metadata.get("repo_fingerprint")
            else fold.base_sha
        ),
        raw_aim=fold.aim,
        hardened_charter=charter,
        control_model=control_model,
        outcome=fold.outcome,
        selected_candidate_id=fold.selected,
        final_best_score=final_score,
        constraints_ok=constraints_ok,
        verified=verified,
        total_wall_ms=(fold.finished_ms - created if fold.finished_ms is not None else None),
        total_tokens=fold.total_tokens,
        total_cost_usd=fold.total_cost,
        phase_count=len(phases),
        trajectory_signature=">".join(p.signature for p in phases),
        seed=int(seed) if seed is not None else None,
        base_commit=str(base_commit) if base_commit else None,
        last_seq=fold.last_seq,
        working_dir=fold.working_dir,
        genome_id=genome_id,
        environment_fingerprint=env_fingerprint,
        total_tool_calls=fold.total_tool_calls,
        stall_count=fold.stall_count,
        escalation_count=fold.escalation_count,
        protected_path_violations=fold.protected_path_violations,
        authority_breaches=fold.authority_breaches,
        budget_breaches=fold.budget_breaches,
    )
    return RunLedgerEntry(
        run=run,
        pairings=pairings,
        phases=phases,
        evaluations=tuple(fold.evaluations),
        adoptions=_adoptions(fold),
    )


def is_terminated(events: Sequence[Event]) -> bool:
    return any(e.type == _TERMINAL_EVENT for e in events)


class EventSource(Protocol):
    """The part of `StoragePort` the registry reads (any event store or in-memory log)."""

    def load_events(self, run_id: RunId) -> Sequence[Event]: ...

    def list_runs(self) -> Sequence[RunId]: ...


class RunRegistry:
    """Ingests runs from the event store into the ledger (the `runs`/`agent_pairings`/... tables).

    Only terminated runs are ingested by default: a live run's trajectory is still moving, and
    priors must be learned from finished outcomes.
    """

    def __init__(self, storage: EventSource | StoragePort, ledger: LedgerPort) -> None:
        self._storage = storage
        self._ledger = ledger

    def ingest(self, run_id: RunId, *, include_active: bool = False) -> RunLedgerEntry | None:
        events = list(self._storage.load_events(run_id))
        if not events or (not include_active and not is_terminated(events)):
            return None
        entry = extract_run_entry(events)
        existing = self._ledger.get_run(entry.run_id)
        if existing is not None and existing == entry:
            return existing
        self._ledger.upsert_run(entry)
        return entry

    def ingest_all(self, *, include_active: bool = False) -> tuple[RunLedgerEntry, ...]:
        out: list[RunLedgerEntry] = []
        for run_id in sorted(self._storage.list_runs()):
            entry = self.ingest(run_id, include_active=include_active)
            if entry is not None:
                out.append(entry)
        return tuple(out)


__all__ = ["EventSource", "RunRegistry", "extract_run_entry", "is_terminated", "iso_to_ms"]
