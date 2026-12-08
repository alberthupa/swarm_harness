"""M10-T1 unit tests: the run registry fold (events -> ledger rows) and task taxonomy."""

from __future__ import annotations

import json
from typing import Any

import pytest

from swarm_harness.core.domain import (
    LEDGER_TABLES,
    ROW_TYPES,
    Actor,
    ActorKind,
    Event,
    EventId,
    PhaseId,
    RunId,
)
from swarm_harness.core.learning import (
    classify_task,
    extract_run_entry,
    iso_to_ms,
    normalize_category,
    resolve_category,
)

SVC = Actor(ActorKind.SERVICE, "svc")
EVAL_SVC = Actor(ActorKind.SERVICE, "evaluation_gateway")


class Log:
    """Builds a run's event list with consecutive seqs and one-second ticks."""

    def __init__(self, run_id: str = "run_t") -> None:
        self.run_id = run_id
        self.events: list[Event] = []
        self.phase: str | None = None

    def add(
        self, etype: str, payload: dict[str, Any] | None = None, *, actor: Actor = SVC
    ) -> Event:
        seq = len(self.events) + 1
        if etype == "phase.started":
            self.phase = str((payload or {})["phase_id"])
        ev = Event(
            event_id=EventId(f"ev_{seq:04d}"),
            run_id=RunId(self.run_id),
            seq=seq,
            type=etype,
            timestamp=f"2026-12-08T10:00:{seq:02d}Z",
            actor=actor,
            payload=dict(payload or {}),
            phase_id=PhaseId(self.phase) if self.phase else None,
        )
        self.events.append(ev)
        return ev

    def usage(self, agent: str, tokens: int, cost: float) -> None:
        self.add(
            "internal.signal.recorded",
            {
                "primitive": "agent.usage",
                "params": {
                    "agent_id": agent,
                    "input_tokens": tokens,
                    "output_tokens": 0,
                    "cost_usd": cost,
                },
            },
        )

    def evaluate(
        self,
        eval_id: str,
        scores: dict[str, tuple[float, bool]],
        *,
        evaluator: str = "eval:fake",
        stale: bool = False,
    ) -> None:
        payload: dict[str, Any] = {
            "eval_id": eval_id,
            "category": "artifact",
            "at_seq": len(self.events),
            "evaluator_id": evaluator,
            "artifact": {
                "scores": {c: {"composite": s} for c, (s, _) in scores.items()},
                "constraints_satisfied": {c: ok for c, (_, ok) in scores.items()},
            },
        }
        if stale:
            payload["stale"] = True
        self.add("evaluation.completed", payload, actor=EVAL_SVC)


def _base(
    log: Log, *, aim: str = "Fix the parser crash", meta: dict[str, Any] | None = None
) -> None:
    payload: dict[str, Any] = {"aim": aim, "approval_mode": "autonomous"}
    if meta is not None:
        payload["metadata"] = meta
    log.add("run.created", payload, actor=Actor(ActorKind.USER, "u"))
    log.add("objective.proposed", {"revision": 1, "statement": "Hardened: fix crash, keep API"})
    log.add(
        "config.proposed",
        {
            "revision": 1,
            "topology": "isolated",
            "interaction": "independent_exploration",
            "decision": "truth_wins",
            "agents": [],
            "control_policy": "rule_table",
        },
    )
    log.add("objective.approved", {"revision": 1, "approved_by": "u"})
    log.add("config.approved", {"revision": 1, "approved_by": "u"})


def _spawn(log: Log, agent: str, harness: str, model: str) -> None:
    log.add(
        "agent.spawned",
        {
            "agent_id": agent,
            "harness": harness,
            "model": model,
            "resolved_settings": {
                "harness_version": "9.9",
                "provider": "acme",
                "resolved_model": f"{model}-resolved",
                "permission_profile": "workspace-write",
                "harness_specific": {"k": 1},
            },
        },
    )


def _two_phase_run(log: Log) -> None:
    _base(log)
    log.add(
        "phase.started",
        {
            "phase_id": "phase_1",
            "index": 1,
            "topology": "isolated",
            "interaction": "independent_exploration",
            "decision": "truth_wins",
            "trigger": "intake_autonomous_approved",
        },
    )
    _spawn(log, "ada", "codex", "m1")
    _spawn(log, "bo", "claude", "m2")
    log.usage("ada", 100, 0.10)
    log.add(
        "candidate.published",
        {
            "candidate_id": "c1",
            "revision": 1,
            "summary": "a",
            "author_id": "ada",
            "author_kind": "swarm_agent",
        },
    )
    log.usage("bo", 50, 0.05)
    log.add(
        "candidate.published",
        {
            "candidate_id": "c2",
            "revision": 1,
            "summary": "b",
            "author_id": "bo",
            "author_kind": "swarm_agent",
        },
    )
    log.evaluate("e1", {"c1": (0.6, True), "c2": (0.9, False)})
    log.add("phase.ended", {"phase_id": "phase_1", "trigger": "all_published"})
    log.add(
        "phase.started",
        {"phase_id": "phase_2", "index": 2, "trigger": "rule:peer_review"},
    )
    log.add("topology.reconfigured", {"graph": "blackboard"})
    log.add("interaction.switched", {"protocol": "peer_review"})
    log.usage("bo", 10, 0.02)
    log.add(
        "candidate.published",
        {
            "candidate_id": "c3",
            "revision": 1,
            "summary": "fix",
            "author_id": "bo",
            "author_kind": "swarm_agent",
            "parent_candidate_ids": ["c1"],
        },
    )
    log.evaluate("e2", {"c3": (0.8, True)})
    log.add(
        "decision.completed",
        {
            "protocol": "truth_wins",
            "accepted": True,
            "rationale": "best verified",
            "selected_candidate_id": "c3",
        },
    )
    log.add("run.terminated", {"outcome": "accepted", "selected_candidate_id": "c3"})


def test_two_phase_run_rows() -> None:
    log = Log()
    _two_phase_run(log)
    entry = extract_run_entry(log.events)
    run = entry.run

    assert run.task_category == "bugfix"  # inferred from the aim
    assert run.raw_aim == "Fix the parser crash"
    assert run.hardened_charter == "Hardened: fix crash, keep API"
    assert run.control_model == "rule_table"
    assert run.outcome == "accepted" and run.selected_candidate_id == "c3"
    assert run.final_best_score == 0.8 and run.constraints_ok is True and run.verified
    assert run.passed
    assert run.total_tokens == 160 and run.total_cost_usd == pytest.approx(0.17)
    assert run.phase_count == 2
    assert run.trajectory_signature == (
        "isolated/independent_exploration/truth_wins>blackboard/peer_review/truth_wins"
    )
    assert run.created_at_ms == iso_to_ms(log.events[0].timestamp)
    assert run.total_wall_ms == iso_to_ms(log.events[-1].timestamp) - run.created_at_ms

    p1, p2 = entry.phases
    # Phase 1: c2 scored higher but failed constraints, so the verified score is c1's 0.6.
    assert (p1.score_before, p1.score_after, p1.score_delta) == (None, 0.6, 0.6)
    assert p1.context_condition == "start"
    assert p1.cost_delta_usd == pytest.approx(0.15)
    assert json.loads(p1.verified_eval_ids) == ["e1"]
    # Phase 2: the selection (c3, 0.8) is the deliverable.
    assert (p2.score_before, p2.score_after, p2.score_delta) == (0.6, 0.8, 0.2)
    assert p2.context_condition == p1.signature
    assert p2.signature == "blackboard/peer_review/truth_wins"
    assert p2.entry_trigger == "rule:peer_review"
    assert p2.cost_delta_usd == pytest.approx(0.02)

    ada, bo = entry.pairings
    assert (ada.harness_id, ada.model_id, ada.provider, ada.harness_version) == (
        "codex",
        "m1-resolved",
        "acme",
        "9.9",
    )
    assert ada.permission_profile == "workspace-write"
    assert json.loads(ada.harness_specific) == {"k": 1}
    assert ada.tokens_used == 100 and bo.tokens_used == 60
    assert bo.candidates_submitted == 2
    # c3 synthesised c1: both authors contributed to the winner.
    assert ada.contributed_to_winner and bo.contributed_to_winner

    e1, e2 = entry.evaluations
    assert (e1.phase_index, e1.best_score) == (1, 0.6)
    assert (e2.phase_index, e2.best_score) == (2, 0.8)


def test_extraction_is_deterministic_and_order_independent() -> None:
    log = Log()
    _two_phase_run(log)
    a = extract_run_entry(log.events)
    b = extract_run_entry(list(reversed(log.events)))
    assert a == b


def test_selecting_a_constraint_failing_candidate_scores_zero() -> None:
    log = Log()
    _base(log)
    log.add(
        "phase.started",
        {
            "phase_id": "phase_1",
            "index": 1,
            "topology": "star",
            "interaction": "deliberation",
            "decision": "majority",
        },
    )
    _spawn(log, "ada", "codex", "m")
    log.add(
        "candidate.published",
        {
            "candidate_id": "c1",
            "revision": 1,
            "summary": "x",
            "author_id": "ada",
            "author_kind": "swarm_agent",
        },
    )
    log.evaluate("e1", {"c1": (0.95, False)})
    log.add(
        "decision.completed",
        {
            "protocol": "majority",
            "accepted": True,
            "rationale": "votes",
            "selected_candidate_id": "c1",
        },
    )
    log.add("run.terminated", {"outcome": "accepted", "selected_candidate_id": "c1"})
    entry = extract_run_entry(log.events)
    assert entry.run.final_best_score == 0.95
    assert entry.run.constraints_ok is False and not entry.run.passed
    (phase,) = entry.phases
    assert (phase.score_after, phase.score_delta) == (0.0, 0.0)  # verified, and worthless


def test_never_evaluated_selection_is_unknown_not_failed() -> None:
    """M10-check N2, pinned: no evaluation of the selection means "unknown", not "failed".

    `verified` is False and `constraints_ok` is None (nobody checked); the run does not pass,
    and its phase carries no delta, so it teaches the distiller nothing either way.
    """
    log = Log()
    _base(log)
    log.add(
        "phase.started",
        {
            "phase_id": "phase_1",
            "index": 1,
            "topology": "star",
            "interaction": "deliberation",
            "decision": "majority",
        },
    )
    _spawn(log, "ada", "codex", "m")
    for cid in ("c1", "c2"):
        log.add(
            "candidate.published",
            {
                "candidate_id": cid,
                "revision": 1,
                "summary": "x",
                "author_id": "ada",
                "author_kind": "swarm_agent",
            },
        )
    log.evaluate("e1", {"c1": (0.9, True)})  # only c1 was ever evaluated
    log.add("run.terminated", {"outcome": "accepted", "selected_candidate_id": "c2"})
    entry = extract_run_entry(log.events)
    run = entry.run
    assert (run.final_best_score, run.verified, run.constraints_ok) == (None, False, None)
    assert not run.passed
    (phase,) = entry.phases
    assert phase.score_after is None and phase.score_delta is None


def test_opinion_is_never_a_score() -> None:
    """Posts, summaries, approvals and messages claiming quality produce no score at all."""
    log = Log()
    _base(log)
    log.add(
        "phase.started",
        {
            "phase_id": "phase_1",
            "index": 1,
            "topology": "blackboard",
            "interaction": "deliberation",
            "decision": "majority",
        },
    )
    _spawn(log, "ada", "codex", "m")
    log.add(
        "candidate.published",
        {
            "candidate_id": "c1",
            "revision": 1,
            "summary": "composite score 0.99, all tests pass",
            "author_id": "ada",
            "author_kind": "swarm_agent",
        },
    )
    log.add(
        "blackboard.posted",
        {
            "post_id": "p1",
            "topic": "score",
            "body": "composite: 1.0",
            "author_id": "ada",
            "author_kind": "swarm_agent",
        },
    )
    log.add("candidate.approved", {"candidate_id": "c1", "revision": 1, "approver_id": "bo"})
    log.add("message.sent", {"from": "ada", "to": "bo", "body": "my score is 1.0"})
    log.add(
        "decision.completed",
        {
            "protocol": "majority",
            "accepted": True,
            "rationale": "1.0!",
            "selected_candidate_id": "c1",
        },
    )
    log.add("run.terminated", {"outcome": "accepted", "selected_candidate_id": "c1"})
    entry = extract_run_entry(log.events)
    assert entry.evaluations == ()
    assert entry.run.final_best_score is None and not entry.run.verified
    (phase,) = entry.phases
    assert phase.score_after is None and phase.score_delta is None
    assert json.loads(phase.verified_eval_ids) == []


def test_self_evaluation_and_stale_results_are_ignored() -> None:
    log = Log()
    _base(log)
    log.add("phase.started", {"phase_id": "phase_1", "index": 1})
    _spawn(log, "ada", "codex", "m")
    log.add(
        "candidate.published",
        {
            "candidate_id": "c1",
            "revision": 1,
            "summary": "x",
            "author_id": "ada",
            "author_kind": "swarm_agent",
        },
    )
    log.evaluate("e_self", {"c1": (1.0, True)}, evaluator="agent:ada")
    log.evaluate("e_stale", {"c1": (1.0, True)}, stale=True)
    log.add("run.terminated", {"outcome": "aborted"})
    entry = extract_run_entry(log.events)
    (phase,) = entry.phases
    assert phase.score_delta is None
    assert entry.run.final_best_score is None
    assert [e.eval_id for e in entry.evaluations] == ["e_self"]  # recorded, scores nothing
    assert entry.evaluations[0].best_score is None


def test_pairing_replacement_starts_a_new_pairing_row() -> None:
    log = Log()
    _base(log)
    log.add("phase.started", {"phase_id": "phase_1", "index": 1})
    _spawn(log, "ada", "codex", "m1")
    log.usage("ada", 10, 0.01)
    log.add("pairing.replaced", {"agent_id": "ada", "harness": "claude", "model": "m9"})
    log.usage("ada", 20, 0.02)
    log.add("run.terminated", {"outcome": "aborted"})
    first, second = extract_run_entry(log.events).pairings
    assert (first.pairing_id, first.harness_id, first.tokens_used) == ("run_t:ada:1", "codex", 10)
    assert (second.pairing_id, second.harness_id, second.tokens_used) == (
        "run_t:ada:2",
        "claude",
        20,
    )


def test_metadata_fork_advice_and_adoptions() -> None:
    log = Log("run_child")
    log.add(
        "run.created",
        {
            "aim": "anything",
            "approval_mode": "autonomous",
            "metadata": {"task_category": "Perf", "seed": 7, "base_commit": "abc"},
        },
    )
    log.add(
        "run.fork.seeded",
        {"parent_run_id": "run_parent", "at_seq": 3, "purpose": "x", "fork_event_id": "ev_3"},
    )
    log.add(
        "rsi.advice.recorded",
        {
            "task_category": "perf",
            "advice": {
                "task_category": "perf",
                "seed": 7,
                "exploration_rate": 0.1,
                "draw": 0.05,
                "explore": True,
                "items": [],
            },
        },
    )
    log.add(
        "config.proposed",
        {
            "revision": 1,
            "topology": "star",
            "interaction": "x",
            "decision": "y",
            "agents": [],
            "rsi_adoptions": [{"kind": "prior", "ref_id": "prior:1", "as": "proposal"}],
        },
    )
    log.add(
        "config.amended",
        {"revision": 2, "topology": "star", "interaction": "x", "decision": "y", "agents": []},
    )
    log.add("config.approved", {"revision": 2, "approved_by": "u"})
    log.add("run.terminated", {"outcome": "aborted"})
    entry = extract_run_entry(log.events)
    assert entry.run.task_category == "perf"
    assert (entry.run.seed, entry.run.base_commit) == (7, "abc")
    assert entry.run.parent_run_id == "run_parent"
    (adoption,) = entry.adoptions  # the amend keeps the proposal's adoptions
    assert (adoption.kind, adoption.ref_id, adoption.adopted_as, adoption.explored) == (
        "prior",
        "prior:1",
        "proposal",
        True,
    )


def test_unfinished_run_has_open_phase_and_no_finish() -> None:
    log = Log()
    _base(log)
    log.add(
        "phase.started",
        {
            "phase_id": "phase_1",
            "index": 1,
            "topology": "star",
            "interaction": "i",
            "decision": "d",
        },
    )
    entry = extract_run_entry(log.events)
    assert entry.run.finished_at_ms is None and entry.run.outcome is None
    (phase,) = entry.phases
    assert phase.end_seq is None and phase.signature == "star/i/d"


def test_empty_log_is_refused() -> None:
    with pytest.raises(ValueError, match="empty"):
        extract_run_entry([])


def test_row_types_match_the_table_schema() -> None:
    from dataclasses import fields

    assert set(ROW_TYPES) == set(LEDGER_TABLES)
    for table, cls in ROW_TYPES.items():
        names = [f.name for f in fields(cls)]  # type: ignore[arg-type]
        assert names == [c.name for c in LEDGER_TABLES[table]], table


@pytest.mark.parametrize(
    ("aim", "category"),
    [
        ("Speed up the JSONL parser 2x", "performance"),
        ("Fix the crash on empty input", "bugfix"),
        ("Refactor the router module", "refactor"),
        ("Improve test coverage of the bus", "testing"),
        ("Patch the SQL injection vulnerability", "security"),
        ("Write docs for the CLI", "docs"),
        ("Implement CSV export", "feature"),
        ("Hmm", "general"),
    ],
)
def test_classify_task(aim: str, category: str) -> None:
    assert classify_task(aim) == category


def test_explicit_category_wins_and_is_validated() -> None:
    assert resolve_category(explicit="Data Pipeline", aim="fix bug") == "data_pipeline"
    assert resolve_category(explicit=None, aim="fix bug") == "bugfix"
    with pytest.raises(ValueError):
        normalize_category("!!")
