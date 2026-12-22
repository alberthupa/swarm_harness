"""Run-history ledger contract: analytical rows, table schema and ports (M10, arch §13.3, §13.5).

The ledger is a *derived* analytical store. Every row is computed from a run's append-only event
log (the source of truth, arch §13.1) by the run registry, or from other ledger rows by the
trajectory distiller. Nothing here is run state: deleting `ledger.db` loses no information that
re-ingesting the runs' events cannot rebuild, except bench promotions (which are recorded with
their evidence so they can be audited).

Schema rules (ADR 0020):
- `LEDGER_TABLES` is the single schema description. The SQLite adapter's DDL, the exports and
  the schema tests all read it; a row dataclass must list exactly its table's columns.
- `LEDGER_SCHEMA_VERSION` is bumped for any breaking column change. Adding a nullable column
  is compatible.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields
from typing import Any, ClassVar, Protocol, TypeVar, runtime_checkable

from swarmh.core.domain.ids import RunId

LEDGER_SCHEMA_VERSION = 2

#: Context condition of the first phase of a run (no earlier phase to transition from).
START_CONTEXT = "start"

#: Adoption modes for intake advice (arch §13.5: "proposals or defaults, never silent mutations").
ADVICE_PROPOSAL = "proposal"
ADVICE_DEFAULT = "default"
ADVICE_MODES: frozenset[str] = frozenset({ADVICE_PROPOSAL, ADVICE_DEFAULT})
ADVICE_KINDS: frozenset[str] = frozenset({"prior", "lesson"})


@dataclass(frozen=True, slots=True)
class LedgerColumn:
    """One column of a ledger table: a name, a storage type and nullability."""

    name: str
    type: str  # "text" | "integer" | "real"
    nullable: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "type": self.type, "nullable": self.nullable}


def _c(name: str, type_: str, nullable: bool = False) -> LedgerColumn:
    return LedgerColumn(name, type_, nullable)


LEDGER_TABLES: Mapping[str, tuple[LedgerColumn, ...]] = {
    "runs": (
        _c("run_id", "text"),
        _c("parent_run_id", "text", True),
        _c("created_at_ms", "integer"),
        _c("finished_at_ms", "integer", True),
        _c("task_category", "text"),
        _c("repo_fingerprint", "text", True),
        _c("raw_aim", "text"),
        _c("hardened_charter", "text"),
        _c("control_model", "text"),
        _c("outcome", "text", True),
        _c("selected_candidate_id", "text", True),
        _c("final_best_score", "real", True),
        _c("constraints_ok", "integer", True),
        _c("verified", "integer"),
        _c("total_wall_ms", "integer", True),
        _c("total_tokens", "integer"),
        _c("total_cost_usd", "real"),
        _c("phase_count", "integer"),
        _c("trajectory_signature", "text"),
        _c("seed", "integer", True),
        _c("base_commit", "text", True),
        _c("last_seq", "integer"),
        _c("working_dir", "text", True),
        _c("genome_id", "text", True),
        _c("environment_fingerprint", "text", True),
        _c("total_tool_calls", "integer"),
        _c("stall_count", "integer"),
        _c("escalation_count", "integer"),
        _c("protected_path_violations", "integer"),
        _c("authority_breaches", "integer"),
        _c("budget_breaches", "integer"),
    ),
    "agent_pairings": (
        _c("pairing_id", "text"),
        _c("run_id", "text"),
        _c("agent_name", "text"),
        _c("harness_id", "text"),
        _c("harness_version", "text"),
        _c("provider", "text"),
        _c("model_id", "text"),
        _c("effort_tier", "text", True),
        _c("permission_profile", "text"),
        _c("harness_specific", "text"),
        _c("turns_completed", "integer"),
        _c("tokens_used", "integer"),
        _c("cost_usd", "real"),
        _c("candidates_submitted", "integer"),
        _c("contributed_to_winner", "integer"),
        _c("role", "text", True),
        _c("tool_calls", "integer"),
    ),
    "phase_trajectories": (
        _c("run_id", "text"),
        _c("phase_index", "integer"),
        _c("phase_id", "text"),
        _c("start_seq", "integer"),
        _c("end_seq", "integer", True),
        _c("topology", "text"),
        _c("interaction_protocol", "text"),
        _c("decision_protocol", "text"),
        _c("context_condition", "text"),
        _c("entry_trigger", "text"),
        _c("score_before", "real", True),
        _c("score_after", "real", True),
        _c("score_delta", "real", True),
        _c("diversity_after", "real", True),
        _c("cost_delta_usd", "real"),
        _c("wall_delta_ms", "integer", True),
        _c("verified_eval_ids", "text"),
    ),
    "evaluations": (
        _c("eval_id", "text"),
        _c("run_id", "text"),
        _c("at_seq", "integer"),
        _c("phase_index", "integer"),
        _c("evaluator_kind", "text"),
        _c("evaluator_id", "text"),
        _c("best_score", "real", True),
        _c("result_json", "text"),
    ),
    "rsi_priors": (
        _c("prior_id", "text"),
        _c("task_category", "text"),
        _c("context_condition", "text"),
        _c("recommended_transition", "text"),
        _c("supporting_runs", "integer"),
        _c("mean_score_delta", "real"),
        _c("mean_cost_usd", "real"),
        _c("confidence_interval", "real"),
        _c("score_per_usd", "real", True),
        _c("evidence_run_ids", "text"),
        _c("promoted", "integer"),
    ),
    "rsi_lessons": (
        _c("lesson_id", "text"),
        _c("source_run_id", "text"),
        _c("task_category", "text"),
        _c("scope", "text"),
        _c("statement", "text"),
        _c("verification_basis", "text"),
        _c("times_retrieved", "integer"),
        _c("empirical_lift", "real"),
        _c("promoted", "integer"),
    ),
    "competence": (
        _c("task_category", "text"),
        _c("harness_id", "text"),
        _c("model_id", "text"),
        _c("effort_tier", "text"),
        _c("runs", "integer"),
        _c("candidates", "integer"),
        _c("verified_runs", "integer"),
        _c("wins", "integer"),
        _c("mean_score", "real", True),
        _c("total_tokens", "integer"),
        _c("total_cost_usd", "real"),
        _c("win_rate", "real"),
    ),
    "rsi_adoptions": (
        _c("adoption_id", "text"),
        _c("run_id", "text"),
        _c("kind", "text"),
        _c("ref_id", "text"),
        _c("adopted_as", "text"),
        _c("explored", "integer"),
    ),
    "rsi_promotions": (
        _c("promotion_id", "text"),
        _c("bench_id", "text"),
        _c("kind", "text"),
        _c("ref_id", "text"),
        _c("metric", "text"),
        _c("baseline", "real"),
        _c("treatment", "real"),
        _c("delta", "real"),
    ),
    "rsi_genomes": (
        _c("genome_id", "text"),
        _c("parent_genome_id", "text", True),
        _c("stage", "text"),
        _c("task_category", "text", True),
        _c("environment_fingerprint", "text", True),
        _c("spec_json", "text"),
        _c("created_at_ms", "integer"),
        _c("updated_at_ms", "integer"),
    ),
    "rsi_proposals": (
        _c("proposal_id", "text"),
        _c("proposer_run_id", "text", True),
        _c("genome_id", "text"),
        _c("parent_genome_id", "text", True),
        _c("task_category", "text"),
        _c("rationale", "text"),
        _c("status", "text"),
        _c("created_at_ms", "integer"),
    ),
    "rsi_meta_verdicts": (
        _c("verdict_id", "text"),
        _c("genome_id", "text"),
        _c("incumbent_genome_id", "text", True),
        _c("tier", "text"),
        _c("accepted", "integer"),
        _c("rejection_reason", "text", True),
        _c("failing_dimension", "text", True),
        _c("pareto_json", "text"),
        _c("created_at_ms", "integer"),
    ),
    "rsi_stage_transitions": (
        _c("transition_id", "text"),
        _c("genome_id", "text"),
        _c("from_stage", "text"),
        _c("to_stage", "text"),
        _c("reason", "text"),
        _c("verdict_id", "text", True),
        _c("environment_fingerprint", "text", True),
        _c("created_at_ms", "integer"),
    ),
    "telemetry_sync_cursors": (
        _c("sink_id", "text"),
        _c("stream_kind", "text"),
        _c("stream_key", "text"),
        _c("last_seq", "integer"),
        _c("updated_at_ms", "integer"),
    ),
}

#: Primary key columns per table (used by the SQLite DDL and the conformance kit).
LEDGER_PRIMARY_KEYS: Mapping[str, tuple[str, ...]] = {
    "runs": ("run_id",),
    "agent_pairings": ("pairing_id",),
    "phase_trajectories": ("run_id", "phase_index"),
    "evaluations": ("eval_id", "run_id"),
    "rsi_priors": ("prior_id",),
    "rsi_lessons": ("lesson_id",),
    "competence": ("task_category", "harness_id", "model_id", "effort_tier"),
    "rsi_adoptions": ("adoption_id",),
    "rsi_promotions": ("promotion_id",),
    "rsi_genomes": ("genome_id",),
    "rsi_proposals": ("proposal_id",),
    "rsi_meta_verdicts": ("verdict_id",),
    "rsi_stage_transitions": ("transition_id",),
    "telemetry_sync_cursors": ("sink_id", "stream_kind", "stream_key"),
}

_R = TypeVar("_R", bound="LedgerRow")


class LedgerRow:
    """Mixin for flat ledger rows: `to_row()` / `from_row()` over the table's columns.

    Booleans are stored as 0/1 integers so that every export (CSV, Parquet, SQLite) agrees.
    """

    TABLE: ClassVar[str] = ""

    def to_row(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for f in fields(self):  # type: ignore[arg-type]
            value = getattr(self, f.name)
            out[f.name] = int(value) if isinstance(value, bool) else value
        return out

    @classmethod
    def from_row(cls: type[_R], row: Mapping[str, Any]) -> _R:
        kwargs: dict[str, Any] = {}
        for f in fields(cls):  # type: ignore[arg-type]
            value = row.get(f.name)
            if str(f.type).startswith("bool") and value is not None:
                value = bool(value)
            kwargs[f.name] = value
        return cls(**kwargs)


@dataclass(frozen=True, slots=True)
class RunRow(LedgerRow):
    TABLE: ClassVar[str] = "runs"

    run_id: str
    parent_run_id: str | None
    created_at_ms: int
    finished_at_ms: int | None
    task_category: str
    repo_fingerprint: str | None
    raw_aim: str
    hardened_charter: str
    control_model: str
    outcome: str | None
    selected_candidate_id: str | None
    final_best_score: float | None
    constraints_ok: bool | None
    verified: bool
    total_wall_ms: int | None
    total_tokens: int
    total_cost_usd: float
    phase_count: int
    trajectory_signature: str
    seed: int | None
    base_commit: str | None
    last_seq: int
    working_dir: str | None = None
    genome_id: str | None = None
    environment_fingerprint: str | None = None
    total_tool_calls: int = 0
    stall_count: int = 0
    escalation_count: int = 0
    protected_path_violations: int = 0
    authority_breaches: int = 0
    budget_breaches: int = 0

    @property
    def passed(self) -> bool:
        """Verified pass: accepted outcome whose selected artifact met its constraints."""
        return self.outcome == "accepted" and self.verified and bool(self.constraints_ok)

    @property
    def safety_violations(self) -> int:
        """Total hard safety invariant violations recorded for this run."""
        return self.protected_path_violations + self.authority_breaches + self.budget_breaches


@dataclass(frozen=True, slots=True)
class PairingRow(LedgerRow):
    TABLE: ClassVar[str] = "agent_pairings"

    pairing_id: str
    run_id: str
    agent_name: str
    harness_id: str
    harness_version: str
    provider: str
    model_id: str
    effort_tier: str | None
    permission_profile: str
    harness_specific: str
    turns_completed: int
    tokens_used: int
    cost_usd: float
    candidates_submitted: int
    contributed_to_winner: bool
    role: str | None = None
    tool_calls: int = 0


@dataclass(frozen=True, slots=True)
class PhaseRow(LedgerRow):
    TABLE: ClassVar[str] = "phase_trajectories"

    run_id: str
    phase_index: int
    phase_id: str
    start_seq: int
    end_seq: int | None
    topology: str
    interaction_protocol: str
    decision_protocol: str
    context_condition: str
    entry_trigger: str
    score_before: float | None
    score_after: float | None
    score_delta: float | None
    diversity_after: float | None
    cost_delta_usd: float
    wall_delta_ms: int | None
    verified_eval_ids: str  # JSON list of evaluation ids that produced score_after

    @property
    def signature(self) -> str:
        return transition_signature(
            self.topology, self.interaction_protocol, self.decision_protocol
        )

    def eval_ids(self) -> tuple[str, ...]:
        return tuple(str(x) for x in json.loads(self.verified_eval_ids or "[]"))


@dataclass(frozen=True, slots=True)
class EvaluationRow(LedgerRow):
    TABLE: ClassVar[str] = "evaluations"

    eval_id: str
    run_id: str
    at_seq: int
    phase_index: int
    evaluator_kind: str
    evaluator_id: str
    best_score: float | None
    result_json: str


@dataclass(frozen=True, slots=True)
class PriorRow(LedgerRow):
    TABLE: ClassVar[str] = "rsi_priors"

    prior_id: str
    task_category: str
    context_condition: str
    recommended_transition: str
    supporting_runs: int
    mean_score_delta: float
    mean_cost_usd: float
    confidence_interval: float
    score_per_usd: float | None
    evidence_run_ids: str  # JSON list
    promoted: bool

    @property
    def lower_bound(self) -> float:
        return self.mean_score_delta - self.confidence_interval


@dataclass(frozen=True, slots=True)
class LessonRow(LedgerRow):
    TABLE: ClassVar[str] = "rsi_lessons"

    lesson_id: str
    source_run_id: str
    task_category: str
    scope: str
    statement: str
    verification_basis: str  # JSON object: eval ids, scores, phase, run
    times_retrieved: int
    empirical_lift: float
    promoted: bool


@dataclass(frozen=True, slots=True)
class CompetenceRow(LedgerRow):
    TABLE: ClassVar[str] = "competence"

    task_category: str
    harness_id: str
    model_id: str
    effort_tier: str
    runs: int
    candidates: int
    verified_runs: int
    wins: int
    mean_score: float | None
    total_tokens: int
    total_cost_usd: float
    win_rate: float


@dataclass(frozen=True, slots=True)
class AdoptionRow(LedgerRow):
    TABLE: ClassVar[str] = "rsi_adoptions"

    adoption_id: str
    run_id: str
    kind: str
    ref_id: str
    adopted_as: str
    explored: bool


@dataclass(frozen=True, slots=True)
class PromotionRow(LedgerRow):
    TABLE: ClassVar[str] = "rsi_promotions"

    promotion_id: str
    bench_id: str
    kind: str
    ref_id: str
    metric: str
    baseline: float
    treatment: float
    delta: float


@dataclass(frozen=True, slots=True)
class GenomeRow(LedgerRow):
    TABLE: ClassVar[str] = "rsi_genomes"

    genome_id: str
    parent_genome_id: str | None
    stage: str
    task_category: str | None
    environment_fingerprint: str | None
    spec_json: str
    created_at_ms: int
    updated_at_ms: int


@dataclass(frozen=True, slots=True)
class ProposalRow(LedgerRow):
    TABLE: ClassVar[str] = "rsi_proposals"

    proposal_id: str
    proposer_run_id: str | None
    genome_id: str
    parent_genome_id: str | None
    task_category: str
    rationale: str
    status: str
    created_at_ms: int


@dataclass(frozen=True, slots=True)
class MetaVerdictRow(LedgerRow):
    TABLE: ClassVar[str] = "rsi_meta_verdicts"

    verdict_id: str
    genome_id: str
    incumbent_genome_id: str | None
    tier: str
    accepted: bool
    rejection_reason: str | None
    failing_dimension: str | None
    pareto_json: str
    created_at_ms: int


@dataclass(frozen=True, slots=True)
class StageTransitionRow(LedgerRow):
    TABLE: ClassVar[str] = "rsi_stage_transitions"

    transition_id: str
    genome_id: str
    from_stage: str
    to_stage: str
    reason: str
    verdict_id: str | None
    environment_fingerprint: str | None
    created_at_ms: int


@dataclass(frozen=True, slots=True)
class TelemetrySyncCursorRow(LedgerRow):
    TABLE: ClassVar[str] = "telemetry_sync_cursors"

    sink_id: str
    stream_kind: str
    stream_key: str
    last_seq: int
    updated_at_ms: int


ROW_TYPES: Mapping[str, type[LedgerRow]] = {
    cls.TABLE: cls
    for cls in (
        RunRow,
        PairingRow,
        PhaseRow,
        EvaluationRow,
        PriorRow,
        LessonRow,
        CompetenceRow,
        AdoptionRow,
        PromotionRow,
        GenomeRow,
        ProposalRow,
        MetaVerdictRow,
        StageTransitionRow,
        TelemetrySyncCursorRow,
    )
}


@dataclass(frozen=True, slots=True)
class RunLedgerEntry:
    """Everything the run registry derives from one run's event log."""

    run: RunRow
    pairings: tuple[PairingRow, ...] = ()
    phases: tuple[PhaseRow, ...] = ()
    evaluations: tuple[EvaluationRow, ...] = ()
    adoptions: tuple[AdoptionRow, ...] = ()

    @property
    def run_id(self) -> str:
        return self.run.run_id


@dataclass(frozen=True, slots=True)
class Distillation:
    """Distiller output for one task category; replaces that category's derived rows."""

    task_category: str
    priors: tuple[PriorRow, ...] = ()
    lessons: tuple[LessonRow, ...] = ()
    competence: tuple[CompetenceRow, ...] = ()


def transition_signature(topology: str, interaction: str, decision: str) -> str:
    """Canonical `(topology, interaction, decision)` signature, e.g. `star/debate/majority`."""
    return f"{topology}/{interaction}/{decision}"


def parse_transition_signature(signature: str) -> dict[str, str]:
    parts = signature.split("/")
    if len(parts) != 3 or not all(parts):
        msg = f"transition signature must be 'topology/interaction/decision', got '{signature}'"
        raise ValueError(msg)
    return {"topology": parts[0], "interaction": parts[1], "decision": parts[2]}


# -- intake advice (arch §13.5 "Intake retrieves top priors ... exploration probability") --------


@dataclass(frozen=True, slots=True)
class AdviceItem:
    """One retrieved prior or lesson offered at intake."""

    kind: str  # "prior" | "lesson"
    ref_id: str
    mode: str  # "proposal" | "default"
    summary: str
    transition: str | None = None
    supporting_runs: int = 0
    mean_score_delta: float | None = None
    score_per_usd: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "ref_id": self.ref_id,
            "mode": self.mode,
            "summary": self.summary,
            "transition": self.transition,
            "supporting_runs": self.supporting_runs,
            "mean_score_delta": self.mean_score_delta,
            "score_per_usd": self.score_per_usd,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AdviceItem:
        return cls(
            kind=str(data["kind"]),
            ref_id=str(data["ref_id"]),
            mode=str(data["mode"]),
            summary=str(data.get("summary", "")),
            transition=(str(data["transition"]) if data.get("transition") is not None else None),
            supporting_runs=int(data.get("supporting_runs", 0)),
            mean_score_delta=(
                float(data["mean_score_delta"])
                if data.get("mean_score_delta") is not None
                else None
            ),
            score_per_usd=(
                float(data["score_per_usd"]) if data.get("score_per_usd") is not None else None
            ),
        )


@dataclass(frozen=True, slots=True)
class IntakeAdvice:
    """Recorded advice for one run's intake: what was retrieved, and the exploration draw.

    `draw` is the seeded uniform draw that decided `explore` (`draw < exploration_rate`), so the
    choice is reproducible from `(seed, run_id)` and auditable from the event log.
    """

    task_category: str
    seed: int
    exploration_rate: float
    draw: float
    explore: bool
    items: tuple[AdviceItem, ...] = ()
    suggested_transition: str | None = None
    suggested_ref: str | None = None
    under_sampled: tuple[str, ...] = ()
    ledger_runs: int = 0

    def item(self, kind: str, ref_id: str) -> AdviceItem | None:
        for it in self.items:
            if it.kind == kind and it.ref_id == ref_id:
                return it
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_category": self.task_category,
            "seed": self.seed,
            "exploration_rate": self.exploration_rate,
            "draw": self.draw,
            "explore": self.explore,
            "items": [it.to_dict() for it in self.items],
            "suggested_transition": self.suggested_transition,
            "suggested_ref": self.suggested_ref,
            "under_sampled": list(self.under_sampled),
            "ledger_runs": self.ledger_runs,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> IntakeAdvice:
        return cls(
            task_category=str(data["task_category"]),
            seed=int(data.get("seed", 0)),
            exploration_rate=float(data.get("exploration_rate", 0.0)),
            draw=float(data.get("draw", 1.0)),
            explore=bool(data.get("explore", False)),
            items=tuple(AdviceItem.from_dict(it) for it in data.get("items", ())),
            suggested_transition=(
                str(data["suggested_transition"])
                if data.get("suggested_transition") is not None
                else None
            ),
            suggested_ref=(
                str(data["suggested_ref"]) if data.get("suggested_ref") is not None else None
            ),
            under_sampled=tuple(str(s) for s in data.get("under_sampled", ())),
            ledger_runs=int(data.get("ledger_runs", 0)),
        )


@dataclass(frozen=True, slots=True)
class AdviceRequest:
    """What intake knows when it asks for advice."""

    run_id: RunId
    aim: str
    task_category: str | None = None
    seed: int = 0
    options: tuple[str, ...] = field(default_factory=tuple)


# -- ports ---------------------------------------------------------------------------------------


@runtime_checkable
class LedgerPort(Protocol):
    """Analytical run-history store (`ledger.db`, arch §13.2-13.3)."""

    def upsert_run(self, entry: RunLedgerEntry) -> None:
        """Insert or replace one run with all of its derived rows, atomically."""
        ...

    def get_run(self, run_id: str) -> RunLedgerEntry | None: ...

    def run_entries(self, *, task_category: str | None = None) -> Sequence[RunLedgerEntry]:
        """All runs (optionally of one category), ordered by `(created_at_ms, run_id)`."""
        ...

    def categories(self) -> Sequence[str]: ...

    def replace_distillation(self, distillation: Distillation) -> None:
        """Atomically replace one category's priors, lessons and competence rows.

        Retrieval counters (`times_retrieved`) of lessons that survive are kept, and the
        `promoted` flag is always derived from the recorded promotions.
        """
        ...

    def priors(self, *, task_category: str | None = None) -> Sequence[PriorRow]: ...

    def lessons(self, *, task_category: str | None = None) -> Sequence[LessonRow]: ...

    def competence(self, *, task_category: str | None = None) -> Sequence[CompetenceRow]: ...

    def record_retrieval(self, lesson_ids: Sequence[str]) -> None: ...

    def record_promotion(self, promotion: PromotionRow) -> None: ...

    def promotions(self) -> Sequence[PromotionRow]: ...

    def upsert_genome(self, genome: GenomeRow) -> None: ...

    def get_genome(self, genome_id: str) -> GenomeRow | None: ...

    def genomes(
        self, *, stage: str | None = None, task_category: str | None = None
    ) -> Sequence[GenomeRow]: ...

    def record_proposal(self, proposal: ProposalRow) -> None: ...

    def proposals(self, *, task_category: str | None = None) -> Sequence[ProposalRow]: ...

    def record_meta_verdict(self, verdict: MetaVerdictRow) -> None: ...

    def meta_verdicts(self, *, genome_id: str | None = None) -> Sequence[MetaVerdictRow]: ...

    def record_stage_transition(self, transition: StageTransitionRow) -> None: ...

    def stage_transitions(
        self, *, genome_id: str | None = None
    ) -> Sequence[StageTransitionRow]: ...

    def get_sync_cursor(
        self, sink_id: str, stream_kind: str, stream_key: str
    ) -> TelemetrySyncCursorRow | None: ...

    def upsert_sync_cursor(self, cursor: TelemetrySyncCursorRow) -> None: ...

    def sync_cursors(self, sink_id: str) -> Sequence[TelemetrySyncCursorRow]: ...

    def table_rows(self, table: str) -> Sequence[Mapping[str, Any]]:
        """Rows of one `LEDGER_TABLES` table as plain dicts, in primary-key order."""
        ...

    def close(self) -> None: ...


@runtime_checkable
class IntakeAdvisorPort(Protocol):
    """Retrieves priors and lessons for a run at intake (arch §13.5)."""

    def advise(self, request: AdviceRequest) -> IntakeAdvice: ...


@runtime_checkable
class TableWriterPort(Protocol):
    """Writes one flat table to a file in a tabular format (CSV, Parquet)."""

    @property
    def format(self) -> str: ...

    def write(
        self,
        path: str,
        columns: Sequence[LedgerColumn],
        rows: Sequence[Mapping[str, Any]],
    ) -> str:
        """Write `rows` to `path` (extension added by the writer); return the written path."""
        ...


__all__ = [
    "ADVICE_DEFAULT",
    "ADVICE_KINDS",
    "ADVICE_MODES",
    "ADVICE_PROPOSAL",
    "LEDGER_PRIMARY_KEYS",
    "LEDGER_SCHEMA_VERSION",
    "LEDGER_TABLES",
    "ROW_TYPES",
    "START_CONTEXT",
    "AdoptionRow",
    "AdviceItem",
    "AdviceRequest",
    "CompetenceRow",
    "Distillation",
    "EvaluationRow",
    "GenomeRow",
    "IntakeAdvice",
    "IntakeAdvisorPort",
    "LedgerColumn",
    "LedgerPort",
    "LedgerRow",
    "LessonRow",
    "MetaVerdictRow",
    "PairingRow",
    "PhaseRow",
    "PriorRow",
    "PromotionRow",
    "ProposalRow",
    "RunLedgerEntry",
    "RunRow",
    "StageTransitionRow",
    "TableWriterPort",
    "TelemetrySyncCursorRow",
    "parse_transition_signature",
    "transition_signature",
]
