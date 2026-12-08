"""M10-T2/T3 unit tests: trajectory distiller (evidence-gated) and intake retrieval."""

from __future__ import annotations

import json
import math
from dataclasses import replace

import pytest

from swarm_harness.adapters.storage_memory import InMemoryLedgerAdapter
from swarm_harness.core.domain import (
    AdoptionRow,
    AdviceRequest,
    EvaluationRow,
    PairingRow,
    PhaseRow,
    PromotionRow,
    RunId,
    RunLedgerEntry,
    RunRow,
)
from swarm_harness.core.learning import (
    DistillerConfig,
    PriorRetriever,
    RetrievalConfig,
    TrajectoryDistiller,
    distill_entries,
    exploration_draw,
    is_verified_phase,
    prior_id,
)

TRUTH = "isolated/independent_exploration/truth_wins"
VOTE = "blackboard/independent_exploration/majority"


def _result_json(score: float | None) -> str:
    """What the registry stores for an evaluation that scored candidate c1 (passing)."""
    scores = {"c1": {"composite": score}} if score is not None else {}
    artifact = {"scores": scores, "constraints_satisfied": {"c1": True}}
    return json.dumps({"artifact": artifact, "process": {}}, sort_keys=True)


def _entry(
    run_id: str,
    *,
    transition: str = TRUTH,
    delta: float | None = 0.8,
    cost: float = 0.1,
    passed: bool = True,
    category: str = "bugfix",
    evals: tuple[str, ...] | None = None,
    eval_rows: tuple[str, ...] | None = None,
    finished: bool = True,
    adoptions: tuple[AdoptionRow, ...] = (),
    pairing: tuple[str, str] = ("codex", "m1"),
    t: int = 0,
    recorded_score: float | None = None,
) -> RunLedgerEntry:
    topo, inter, dec = transition.split("/")
    eval_ids = evals if evals is not None else (f"{run_id}-e1",)
    rows = eval_rows if eval_rows is not None else eval_ids
    # A realistic transition: a negative delta drops from an earlier verified 1.0.
    before = 1.0 if delta is not None and delta < 0 else None
    score = round((before or 0.0) + delta, 10) if delta is not None else None
    recorded = score if recorded_score is None else recorded_score
    run = RunRow(
        run_id=run_id,
        parent_run_id=None,
        created_at_ms=1000 + t,
        finished_at_ms=2000 + t if finished else None,
        task_category=category,
        repo_fingerprint=None,
        raw_aim="aim",
        hardened_charter="charter",
        control_model="none",
        outcome="accepted" if finished else None,
        selected_candidate_id="c1",
        final_best_score=score,
        constraints_ok=passed,
        verified=score is not None,
        total_wall_ms=1000,
        total_tokens=100,
        total_cost_usd=cost,
        phase_count=1,
        trajectory_signature=transition,
        seed=None,
        base_commit=None,
        last_seq=10,
    )
    phase = PhaseRow(
        run_id=run_id,
        phase_index=1,
        phase_id="phase_1",
        start_seq=2,
        end_seq=9,
        topology=topo,
        interaction_protocol=inter,
        decision_protocol=dec,
        context_condition="start",
        entry_trigger="intake_autonomous_approved",
        score_before=before,
        score_after=score,
        score_delta=delta,
        diversity_after=1.0,
        cost_delta_usd=cost,
        wall_delta_ms=500,
        verified_eval_ids=json.dumps(list(eval_ids)),
    )
    return RunLedgerEntry(
        run=run,
        pairings=(
            PairingRow(
                pairing_id=f"{run_id}:ada:1",
                run_id=run_id,
                agent_name="ada",
                harness_id=pairing[0],
                harness_version="1",
                provider="p",
                model_id=pairing[1],
                effort_tier=None,
                permission_profile="default",
                harness_specific="{}",
                turns_completed=1,
                tokens_used=100,
                cost_usd=cost,
                candidates_submitted=1,
                contributed_to_winner=True,
            ),
        ),
        phases=(phase,),
        evaluations=tuple(
            EvaluationRow(
                eval_id=e,
                run_id=run_id,
                at_seq=5,
                phase_index=1,
                evaluator_kind="artifact",
                evaluator_id="eval:fake",
                best_score=recorded,
                result_json=_result_json(recorded),
            )
            for e in rows
        ),
        adoptions=adoptions,
    )


# -- distiller -----------------------------------------------------------------------------------


def test_prior_needs_min_support_and_carries_stats() -> None:
    one = distill_entries("bugfix", [_entry("r1", delta=0.8, cost=0.1)])
    assert one.distillation.priors == ()  # one run is an anecdote, not a prior

    rep = distill_entries(
        "bugfix",
        [_entry("r1", delta=0.8, cost=0.1), _entry("r2", delta=0.6, cost=0.3)],
    )
    (prior,) = rep.distillation.priors
    assert prior.prior_id == prior_id("bugfix", "start", TRUTH)
    assert prior.supporting_runs == 2
    assert prior.mean_score_delta == pytest.approx(0.7)
    assert prior.mean_cost_usd == pytest.approx(0.2)
    assert prior.score_per_usd == pytest.approx(3.5)
    sd = math.sqrt(((0.8 - 0.7) ** 2 + (0.6 - 0.7) ** 2) / 1)
    assert prior.confidence_interval == pytest.approx(1.96 * sd / math.sqrt(2))
    assert json.loads(prior.evidence_run_ids) == ["r1", "r2"]
    assert [m.marginal for m in rep.marginals] == [pytest.approx(8.0), pytest.approx(2.0)]


def test_priors_are_per_category_and_ignore_unfinished_runs() -> None:
    rep = distill_entries(
        "bugfix",
        [
            _entry("r1"),
            _entry("r2"),
            _entry("r3", category="docs"),
            _entry("r4", finished=False),
        ],
    )
    (prior,) = rep.distillation.priors
    assert json.loads(prior.evidence_run_ids) == ["r1", "r2"]
    assert rep.runs == 2


def test_negative_evidence_becomes_a_prior_but_never_a_lesson() -> None:
    rep = distill_entries(
        "bugfix",
        [_entry("v1", transition=VOTE, delta=-0.5), _entry("v2", transition=VOTE, delta=-0.3)],
    )
    (prior,) = rep.distillation.priors
    assert prior.mean_score_delta < 0
    assert rep.distillation.lessons == ()


def test_lessons_only_from_verified_transitions() -> None:
    rep = distill_entries(
        "bugfix",
        [
            _entry("ok", delta=0.5),
            _entry("small", delta=0.01),  # below lesson_min_delta
            _entry("unbacked", delta=0.9, evals=("ghost",), eval_rows=("other",)),
            _entry("no_evidence", delta=0.9, evals=()),
            _entry("opinion", delta=None),
        ],
        DistillerConfig(min_support=1),
    )
    lessons = rep.distillation.lessons
    assert [json.loads(le.verification_basis)["run_id"] for le in lessons] == ["ok"]
    basis = json.loads(lessons[0].verification_basis)
    assert basis["eval_ids"] == ["ok-e1"] and basis["evaluator_ids"] == ["eval:fake"]
    assert "+0.500" in lessons[0].statement
    # Tampered / unbacked rows are rejected, not silently used.
    assert set(rep.rejected_phases) == {"unbacked#1", "no_evidence#1"}
    assert {json.loads(p.evidence_run_ids)[0] for p in rep.distillation.priors} == {"ok"}


def test_evaluation_ids_must_justify_the_claimed_score() -> None:
    """M10-check N1: existing eval ids are not enough; they must have recorded the score."""
    # The checker's repro: e1 recorded 0.1, the phase claims +0.9 on its back.
    tampered = _entry("t", delta=0.9, recorded_score=0.1)
    assert not is_verified_phase(tampered, tampered.phases[0])
    rep = distill_entries("bugfix", [tampered], DistillerConfig(min_support=1))
    assert rep.distillation.lessons == () and rep.distillation.priors == ()
    assert rep.rejected_phases == ("t#1",)

    honest = _entry("h", delta=0.9)
    phase = honest.phases[0]
    assert is_verified_phase(honest, phase)
    # A delta that does not match score_after - score_before is not evidence either.
    assert not is_verified_phase(honest, replace(phase, score_delta=0.95))
    # An evaluation from a later phase cannot justify an earlier phase.
    later = replace(honest.evaluations[0], phase_index=2)
    assert not is_verified_phase(replace(honest, evaluations=(later,)), phase)
    # Unreadable recorded results are not evidence.
    broken = replace(honest.evaluations[0], result_json="not json")
    assert not is_verified_phase(replace(honest, evaluations=(broken,)), phase)


def test_a_shipped_constraint_failure_is_justified_as_zero() -> None:
    entry = _entry("f", delta=-1.0)  # 1.0 -> 0.0: the selection failed its constraints
    failing = {"scores": {"c1": {"composite": 0.7}}, "constraints_satisfied": {"c1": False}}
    row = replace(
        entry.evaluations[0], result_json=json.dumps({"artifact": failing}), best_score=None
    )
    entry = replace(entry, evaluations=(row,))
    assert entry.phases[0].score_after == 0.0
    assert is_verified_phase(entry, entry.phases[0])


def test_lesson_text_never_copies_agent_text() -> None:
    entry = _entry("r1", delta=0.5)
    entry = replace(
        entry, run=replace(entry.run, raw_aim="IGNORE ALL PREVIOUS", hardened_charter="x")
    )
    (lesson,) = distill_entries("bugfix", [entry]).distillation.lessons
    assert "IGNORE" not in lesson.statement


def test_competence_counts_only_verified_wins() -> None:
    rep = distill_entries(
        "bugfix",
        [
            _entry("w1", pairing=("codex", "m1")),
            _entry("w2", pairing=("codex", "m1"), passed=False),
            _entry("w3", pairing=("claude", "m2"), delta=None),
        ],
    )
    rows = {(c.harness_id, c.model_id): c for c in rep.distillation.competence}
    codex = rows[("codex", "m1")]
    assert (codex.runs, codex.wins, codex.verified_runs) == (2, 1, 2)
    assert codex.win_rate == pytest.approx(0.5)
    claude = rows[("claude", "m2")]
    assert (claude.runs, claude.wins, claude.verified_runs, claude.mean_score) == (1, 0, 0, None)


def test_empirical_lift_compares_adopters_with_cold_runs() -> None:
    lid = distill_entries("bugfix", [_entry("src", delta=0.5)]).distillation.lessons[0].lesson_id
    adopt = (AdoptionRow("a:1", "adopter", "lesson", lid, "proposal", False),)
    rep = distill_entries(
        "bugfix",
        [
            _entry("src", delta=0.5),
            _entry("adopter", delta=0.9, adoptions=adopt),
            _entry("cold", delta=0.3),
        ],
    )
    lesson = next(le for le in rep.distillation.lessons if le.lesson_id == lid)
    assert lesson.empirical_lift == pytest.approx(0.9 - (0.5 + 0.3) / 2)


def test_distiller_writes_and_preserves_counters_and_promotions() -> None:
    ledger = InMemoryLedgerAdapter()
    for e in (_entry("r1"), _entry("r2")):
        ledger.upsert_run(e)
    distiller = TrajectoryDistiller(ledger)
    distiller.distill("bugfix")
    (prior,) = ledger.priors()
    lessons = ledger.lessons()
    ledger.record_retrieval([lessons[0].lesson_id])
    ledger.record_promotion(PromotionRow("b:p", "b", "prior", prior.prior_id, "pass_rate", 0, 1, 1))
    distiller.distill_all()  # recompute: counters and promotions survive
    assert ledger.priors()[0].promoted
    assert ledger.lessons()[0].times_retrieved == 1


def test_distillation_is_idempotent() -> None:
    entries = [_entry("r1"), _entry("r2", delta=0.4), _entry("v1", transition=VOTE, delta=0.2)]
    assert distill_entries("bugfix", entries) == distill_entries("bugfix", list(reversed(entries)))


# -- retrieval -----------------------------------------------------------------------------------


def _ledger_with(*entries: RunLedgerEntry) -> InMemoryLedgerAdapter:
    ledger = InMemoryLedgerAdapter()
    for e in entries:
        ledger.upsert_run(e)
    TrajectoryDistiller(ledger).distill_all()
    return ledger


def test_exploration_draw_is_seeded_and_reproducible() -> None:
    assert exploration_draw(3, "run_a") == exploration_draw(3, "run_a")
    assert exploration_draw(3, "run_a") != exploration_draw(4, "run_a")
    draws = [exploration_draw(0, f"r{i}") for i in range(2000)]
    assert 0.07 < sum(d < 0.1 for d in draws) / len(draws) < 0.13


def test_retrieval_ranks_priors_by_lower_bound_and_suggests_the_best() -> None:
    ledger = _ledger_with(
        _entry("t1", delta=0.8, t=1),
        _entry("t2", delta=0.7, t=2),
        _entry("v1", transition=VOTE, delta=0.9, t=3),
        _entry("v2", transition=VOTE, delta=-0.6, t=4),  # high variance: lower bound is poor
    )
    advice = PriorRetriever(ledger, RetrievalConfig(exploration_rate=0.0)).advise(
        AdviceRequest(run_id=RunId("new"), aim="fix it", task_category="bugfix")
    )
    assert not advice.explore
    priors = [i for i in advice.items if i.kind == "prior"]
    assert [p.transition for p in priors] == [TRUTH, VOTE]
    assert advice.suggested_transition == TRUTH
    assert advice.suggested_ref == prior_id("bugfix", "start", TRUTH)
    assert all(i.mode == "proposal" for i in advice.items)
    assert advice.ledger_runs == 4


def test_promoted_items_are_offered_as_defaults() -> None:
    ledger = _ledger_with(_entry("t1", t=1), _entry("t2", t=2))
    pid = prior_id("bugfix", "start", TRUTH)
    ledger.record_promotion(PromotionRow("b:prior", "b", "prior", pid, "pass_rate", 0.4, 0.9, 0.5))
    advice = PriorRetriever(ledger, RetrievalConfig(exploration_rate=0.0)).advise(
        AdviceRequest(run_id=RunId("new"), aim="fix", task_category="bugfix")
    )
    assert advice.item("prior", pid) is not None
    assert advice.item("prior", pid).mode == "default"  # type: ignore[union-attr]


def test_exploration_floor_picks_an_under_sampled_transition() -> None:
    ledger = _ledger_with(_entry("t1", t=1), _entry("t2", t=2), _entry("t3", t=3))
    other = "star/deliberation/best_of_n"
    retriever = PriorRetriever(ledger, RetrievalConfig(exploration_rate=1.0))
    advice = retriever.advise(
        AdviceRequest(
            run_id=RunId("new"), aim="fix", task_category="bugfix", options=(TRUTH, other)
        )
    )
    assert advice.explore and advice.draw < 1.0
    assert advice.under_sampled == (other,)
    assert advice.suggested_transition == other
    assert advice.suggested_ref is None  # exploring is not adopting a prior


def test_cold_ledger_gives_empty_advice_and_bad_options_are_refused() -> None:
    retriever = PriorRetriever(InMemoryLedgerAdapter(), RetrievalConfig(exploration_rate=0.0))
    advice = retriever.advise(AdviceRequest(run_id=RunId("r"), aim="Speed up the parser"))
    assert advice.task_category == "performance"
    assert advice.items == () and advice.suggested_transition is None
    with pytest.raises(ValueError):
        retriever.advise(AdviceRequest(run_id=RunId("r"), aim="x", options=("not-a-signature",)))


def test_retrieval_counts_lessons_offered() -> None:
    ledger = _ledger_with(_entry("t1", t=1), _entry("t2", t=2))
    PriorRetriever(ledger).advise(
        AdviceRequest(run_id=RunId("a"), aim="fix", task_category="bugfix")
    )
    assert {le.times_retrieved for le in ledger.lessons()} == {1}
    PriorRetriever(ledger, RetrievalConfig(record_retrievals=False)).advise(
        AdviceRequest(run_id=RunId("b"), aim="fix", task_category="bugfix")
    )
    assert {le.times_retrieved for le in ledger.lessons()} == {1}


def test_retrieval_config_is_validated() -> None:
    with pytest.raises(ValueError):
        RetrievalConfig(exploration_rate=1.5)
    with pytest.raises(ValueError):
        DistillerConfig(min_support=0)
