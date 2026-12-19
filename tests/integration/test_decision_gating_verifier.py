"""Integration tests for Phase 4 authoritative decision gating & truth-wins hardening."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest

from swarmh.adapters.evaluator_deterministic import (
    DeterministicVerifierAdapter,
    InProcessRunner,
)
from swarmh.adapters.evaluator_fake import FakeEvaluatorAdapter
from swarmh.adapters.harness_fake import FakeHarnessDriver
from swarmh.adapters.session_fake import FakeSessionAdapter
from swarmh.adapters.storage_sqlite import SqliteStorageAdapter
from swarmh.adapters.workspace_fake import FakeWorkspaceAdapter
from swarmh.core.daemon import SwarmDaemon
from swarmh.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandStatus,
    Envelope,
    EnvelopeId,
    EvaluationRequest,
    EvaluationResult,
    PrimitiveMode,
    RunId,
    find_verified_independent_evaluation,
)

pytestmark = pytest.mark.integration

_USER = Actor(kind=ActorKind.USER, id="u1")
_AGENT_A = Actor(kind=ActorKind.SWARM_AGENT, id="agent-a")


def _env(
    run_id: RunId,
    seq: int,
    primitive: str,
    params: dict[str, Any],
    *,
    actor: Actor = _USER,
) -> Envelope:
    return Envelope(
        envelope_id=EnvelopeId(f"env_{run_id}_{seq:04d}"),
        command_id=CommandId(f"cmd_{run_id}_{seq:04d}"),
        run_id=run_id,
        actor=actor,
        mode=PrimitiveMode.COMMAND,
        primitive=primitive,
        params=params,
    )


class _ControllableDeterministicAdapter(DeterministicVerifierAdapter):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.started = threading.Event()
        self.release = threading.Event()
        self.should_block = False
        self.raise_worker_error = False

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        if self.should_block:
            self.started.set()
            self.release.wait(timeout=5.0)
        if self.raise_worker_error:
            msg = "simulated worker crash"
            raise RuntimeError(msg)
        return super().evaluate(request)


def _setup_truth_wins_run(
    daemon: SwarmDaemon,
    run_id: RunId,
    src_dir: Path,
    profile: dict[str, Any],
    *,
    usage: str = "both",
    extra_evaluators: list[dict[str, Any]] | None = None,
) -> None:
    d = daemon.bus.dispatch
    evals: list[dict[str, Any]] = [
        {"evaluator_id": "eval:deterministic", "usage": usage, "profile": profile},
        *(extra_evaluators or []),
    ]
    assert (
        d(
            _env(run_id, 1, "run.create", {"aim": "Truth gate", "approval_mode": "autonomous"})
        ).status
        is CommandStatus.ACCEPTED
    )
    assert (
        d(_env(run_id, 2, "objective.propose", {"statement": "Produce valid answer"})).status
        is CommandStatus.ACCEPTED
    )
    assert (
        d(
            _env(
                run_id,
                3,
                "config.propose",
                {
                    "topology": "mesh",
                    "interaction": "independent_exploration",
                    "decision": "truth_wins",
                    "agents": [{"agent_id": "agent-a", "harness": "fake", "model": "m1"}],
                    "evaluators": evals,
                },
            )
        ).status
        is CommandStatus.ACCEPTED
    )
    assert (
        d(_env(run_id, 4, "workspace.init", {"source": str(src_dir)})).status
        is CommandStatus.ACCEPTED
    )


def test_checkpoint_pass_cannot_authorize_truth_wins_but_decision_pass_can(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "result.json").write_text("{}", encoding="utf-8")

    ws = FakeWorkspaceAdapter(tmp_path / "ws")
    storage = SqliteStorageAdapter(tmp_path / "store")
    adapter = DeterministicVerifierAdapter(
        snapshot_reader=ws, storage=storage, runner=InProcessRunner()
    )
    daemon = SwarmDaemon(
        storage=storage,
        session_port=FakeSessionAdapter(),
        drivers={"fake": FakeHarnessDriver("fake")},
        evaluators={"eval:deterministic": adapter},
        workspace=ws,
        async_evaluations=False,
    )
    run_id = RunId("r-tw-gate")
    profile = {
        "id": "answer",
        "version": 1,
        "allowed_paths": ["result.json"],
        "artifact_checks": [
            {"id": "01_valid", "kind": "json.valid", "path": "result.json"},
            {"id": "02_ans", "kind": "json.has_key", "path": "result.json", "key": "answer"},
        ],
    }

    try:
        _setup_truth_wins_run(daemon, run_id, src, profile)

        # Publish candidate A with valid answer on a pinned git tree commit.
        assert (
            daemon.bus.dispatch(
                _env(
                    run_id,
                    10,
                    "tree.create",
                    {"name": "t-a", "base_ref": "base", "owner_agent_id": "agent-a"},
                )
            ).status
            is CommandStatus.ACCEPTED
        )
        ws.write_file(run_id, "t-a", "result.json", '{"answer": 42}')
        assert (
            daemon.bus.dispatch(
                _env(run_id, 11, "tree.commit", {"tree_id": "t-a", "message": "r1"})
            ).status
            is CommandStatus.ACCEPTED
        )
        assert (
            daemon.bus.dispatch(
                _env(
                    run_id,
                    12,
                    "candidate.publish",
                    {"candidate_id": "cand-a", "summary": "r1", "tree_id": "t-a"},
                    actor=_AGENT_A,
                )
            ).status
            is CommandStatus.ACCEPTED
        )

        # 1. Passing checkpoint MUST NOT unlock decision.result or run.terminate(accepted)!
        cp = daemon.bus.dispatch(_env(run_id, 13, "evaluation.checkpoint", {}))
        assert cp.status is CommandStatus.ACCEPTED
        cp_rec = daemon.bus.state_store.projections(run_id).evaluation.checkpoints[
            cp.result["eval_id"]
        ]
        assert cp_rec["checkpoint"]["verdicts"]["cand-a"] == "pass"

        bad_dec = daemon.bus.dispatch(
            _env(
                run_id,
                14,
                "decision.result",
                {"selected_candidate_id": "cand-a", "rationale": "checkpoint passed"},
            )
        )
        assert bad_dec.status is CommandStatus.REJECTED
        assert bad_dec.error_code == "truth_invariant_violation"

        bad_term = daemon.bus.dispatch(
            _env(
                run_id,
                15,
                "run.terminate",
                {"outcome": "accepted", "selected_candidate_id": "cand-a"},
            )
        )
        assert bad_term.status is CommandStatus.REJECTED
        assert bad_term.error_code == "truth_invariant_violation"

        # 2. Fresh authoritative evaluation.request unlocks truth_wins decision AND termination!
        ev_req = daemon.bus.dispatch(
            _env(
                run_id,
                16,
                "evaluation.request",
                {"category": "artifact", "candidate_ids": ["cand-a"]},
            )
        )
        assert ev_req.status is CommandStatus.ACCEPTED
        proj = daemon.bus.state_store.projections(run_id)
        assert proj.evaluation.latest_eval_id == ev_req.result["eval_id"]
        assert proj.run_state.status == "running"

        # 3. Publish r2 (invalidating r1's decision pass) -> acceptance MUST now refuse!
        ws.write_file(run_id, "t-a", "result.json", '{"answer": 43}')
        assert (
            daemon.bus.dispatch(
                _env(run_id, 17, "tree.commit", {"tree_id": "t-a", "message": "r2"})
            ).status
            is CommandStatus.ACCEPTED
        )
        assert (
            daemon.bus.dispatch(
                _env(
                    run_id,
                    18,
                    "candidate.publish",
                    {"candidate_id": "cand-a", "summary": "r2", "tree_id": "t-a"},
                    actor=_AGENT_A,
                )
            ).status
            is CommandStatus.ACCEPTED
        )
        stale_term = daemon.bus.dispatch(
            _env(
                run_id,
                19,
                "run.terminate",
                {"outcome": "accepted", "selected_candidate_id": "cand-a"},
            )
        )
        assert stale_term.status is CommandStatus.REJECTED
        assert stale_term.error_code == "truth_invariant_violation"

        # 4. Re-evaluate r2 -> passes, then amend criteria -> invalidates again!
        ev_r2 = daemon.bus.dispatch(
            _env(
                run_id,
                20,
                "evaluation.request",
                {"category": "artifact", "candidate_ids": ["cand-a"]},
            )
        )
        assert ev_r2.status is CommandStatus.ACCEPTED
        assert (
            daemon.bus.dispatch(
                _env(run_id, 21, "objective.amend", {"statement": "Updated criteria v2"})
            ).status
            is CommandStatus.ACCEPTED
        )
        assert (
            daemon.bus.dispatch(_env(run_id, 22, "objective.approve", {"revision": 2})).status
            is CommandStatus.ACCEPTED
        )
        criteria_stale = daemon.bus.dispatch(
            _env(
                run_id,
                23,
                "run.terminate",
                {"outcome": "accepted", "selected_candidate_id": "cand-a"},
            )
        )
        assert criteria_stale.status is CommandStatus.REJECTED
        assert criteria_stale.error_code == "truth_invariant_violation"

        # 5. Fresh evaluation against criteria v2 succeeds -> decision.request + terminate accept!
        ev_v2 = daemon.bus.dispatch(
            _env(
                run_id,
                24,
                "evaluation.request",
                {"category": "artifact", "candidate_ids": ["cand-a"]},
            )
        )
        assert ev_v2.status is CommandStatus.ACCEPTED
        dec_req = daemon.bus.dispatch(
            _env(run_id, 25, "decision.request", {"candidate_ids": ["cand-a"]})
        )
        assert dec_req.status is CommandStatus.ACCEPTED
        latest_dec = daemon.bus.state_store.projections(run_id).control.latest_decision
        assert latest_dec is not None and latest_dec.accepted is True
        assert latest_dec.selected_candidate_id == "cand-a"
        assert latest_dec.verified_by_eval_id == ev_v2.result["eval_id"]

        term_ok = daemon.bus.dispatch(
            _env(
                run_id,
                26,
                "run.terminate",
                {"outcome": "accepted", "selected_candidate_id": "cand-a"},
            )
        )
        assert term_ok.status is CommandStatus.ACCEPTED
    finally:
        daemon.close()
        storage.close()


def test_newest_failure_or_retry_supersedes_older_pass() -> None:
    """Pure newest-first invariant: a newer failure or pending/failed retry blocks an older pass."""
    results: dict[str, dict[str, Any]] = {
        "eval_r_0001": {
            "eval_id": "eval_r_0001",
            "category": "artifact",
            "at_seq": 10,
            "requested_at_seq": 10,
            "status": "completed",
            "evaluator_id": "eval:deterministic",
            "criteria_revision": 1,
            "spec_digest": "s1",
            "candidate_revisions": {"cand-a": 1},
            "artifact": {
                "constraints_satisfied": {"cand-a": True},
                "scores": {"cand-a": {"composite": 1.0}},
                "provenance": {"cand-a": "pinned_snapshot"},
            },
        },
        "eval_r_0002": {
            "eval_id": "eval_r_0002",
            "category": "artifact",
            "at_seq": 20,
            "requested_at_seq": 20,
            "status": "completed",
            "evaluator_id": "eval:deterministic",
            "criteria_revision": 1,
            "spec_digest": "s1",
            "candidate_revisions": {"cand-a": 1},
            "artifact": {
                "constraints_satisfied": {"cand-a": False},
                "scores": {"cand-a": {"composite": 0.5}},
                "provenance": {"cand-a": "pinned_snapshot"},
            },
        },
    }
    # Newer failure beats older pass!
    assert (
        find_verified_independent_evaluation(
            "cand-a",
            candidate_author_id="agent-a",
            candidate_revision=1,
            evaluation_results=results,
            required_criteria_revision=1,
            required_spec_digest="s1",
            required_evaluator_id="eval:deterministic",
        )
        is None
    )

    # Even if eval_r_0001 passed, a newer pending/failed retry in requests blocks it!
    only_pass = {"eval_r_0001": results["eval_r_0001"]}
    requests_with_failed_retry = {
        "eval_r_0001": {
            "eval_id": "eval_r_0001",
            "category": "artifact",
            "evaluator_id": "eval:deterministic",
            "criteria_revision": 1,
            "spec_digest": "s1",
            "candidate_revisions": {"cand-a": 1},
            "requested_at_seq": 10,
            "status": "completed",
        },
        "eval_r_0002": {
            "eval_id": "eval_r_0002",
            "category": "artifact",
            "evaluator_id": "eval:deterministic",
            "criteria_revision": 1,
            "spec_digest": "s1",
            "candidate_revisions": {"cand-a": 1},
            "requested_at_seq": 20,
            "status": "failed",
        },
    }
    assert (
        find_verified_independent_evaluation(
            "cand-a",
            candidate_author_id="agent-a",
            candidate_revision=1,
            evaluation_results=only_pass,
            evaluation_requests=requests_with_failed_retry,
            required_criteria_revision=1,
            required_spec_digest="s1",
            required_evaluator_id="eval:deterministic",
        )
        is None
    )

    # Unpinned workdir provenance is hard-blocked from strict truth_wins!
    unpinned = {
        "eval_r_0001": {
            **results["eval_r_0001"],
            "artifact": {
                **results["eval_r_0001"]["artifact"],
                "provenance": {"cand-a": "unpinned_workdir"},
            },
        }
    }
    assert (
        find_verified_independent_evaluation(
            "cand-a",
            candidate_author_id="agent-a",
            candidate_revision=1,
            evaluation_results=unpinned,
            required_criteria_revision=1,
            required_spec_digest="s1",
            required_evaluator_id="eval:deterministic",
        )
        is None
    )


def test_inflight_supersession_worker_failure_unbound_and_sole_evaluator_rules(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "result.json").write_text('{"answer": 1}', encoding="utf-8")

    ws = FakeWorkspaceAdapter(tmp_path / "ws")
    storage = SqliteStorageAdapter(tmp_path / "store")
    adapter = _ControllableDeterministicAdapter(
        snapshot_reader=ws, storage=storage, runner=InProcessRunner()
    )
    daemon = SwarmDaemon(
        storage=storage,
        session_port=FakeSessionAdapter(),
        drivers={"fake": FakeHarnessDriver("fake")},
        evaluators={
            "eval:deterministic": adapter,
            "eval:fake": FakeEvaluatorAdapter(evaluator_id="eval:fake"),
        },
        workspace=ws,
        async_evaluations=True,
    )
    run_id = RunId("r-tw-sup")
    profile = {
        "id": "answer",
        "version": 1,
        "allowed_paths": ["result.json"],
        "artifact_checks": [{"id": "01_valid", "kind": "json.valid", "path": "result.json"}],
    }

    try:
        _setup_truth_wins_run(daemon, run_id, src, profile)

        # 1. Pairing deterministic decision evaluator with weaker evaluator is rejected.
        ambig = daemon.bus.dispatch(
            _env(
                run_id,
                10,
                "evaluation.configure",
                {
                    "evaluators": [
                        {"evaluator_id": "eval:deterministic", "usage": "both", "profile": profile},
                        {"evaluator_id": "eval:fake"},
                    ]
                },
            )
        )
        assert ambig.status is CommandStatus.REJECTED
        assert ambig.error_code == "ambiguous_decision_evaluator"

        # 2. Unbound candidate (no tree_commit) rejected at evaluation.request.
        assert (
            daemon.bus.dispatch(
                _env(
                    run_id,
                    11,
                    "candidate.publish",
                    {"candidate_id": "cand-unbound", "summary": "no tree"},
                    actor=_AGENT_A,
                )
            ).status
            is CommandStatus.ACCEPTED
        )
        unbound_req = daemon.bus.dispatch(
            _env(
                run_id,
                12,
                "evaluation.request",
                {"category": "artifact", "candidate_ids": ["cand-unbound"]},
            )
        )
        assert unbound_req.status is CommandStatus.REJECTED
        assert unbound_req.error_code == "unbound_candidate_artifact"

        # 3. In-flight supersession: publish r2 while r1 eval is blocked -> evaluation.superseded.
        assert (
            daemon.bus.dispatch(
                _env(
                    run_id,
                    13,
                    "tree.create",
                    {"name": "t-a", "base_ref": "base", "owner_agent_id": "agent-a"},
                )
            ).status
            is CommandStatus.ACCEPTED
        )
        assert (
            daemon.bus.dispatch(
                _env(
                    run_id,
                    14,
                    "candidate.publish",
                    {"candidate_id": "cand-a", "summary": "r1", "tree_id": "t-a"},
                    actor=_AGENT_A,
                )
            ).status
            is CommandStatus.ACCEPTED
        )
        adapter.should_block = True
        req1 = daemon.bus.dispatch(
            _env(
                run_id,
                15,
                "evaluation.request",
                {"category": "artifact", "candidate_ids": ["cand-a"]},
            )
        )
        assert req1.status is CommandStatus.ACCEPTED
        ev1 = req1.result["eval_id"]
        assert adapter.started.wait(timeout=3.0)
        assert daemon.bus.state_store.projections(run_id).run_state.status == "evaluating"

        # Publish r2 while ev1 is in flight!
        ws.write_file(run_id, "t-a", "result.json", '{"answer": 2}')
        assert (
            daemon.bus.dispatch(
                _env(run_id, 16, "tree.commit", {"tree_id": "t-a", "message": "r2"})
            ).status
            is CommandStatus.ACCEPTED
        )
        assert (
            daemon.bus.dispatch(
                _env(
                    run_id,
                    17,
                    "candidate.publish",
                    {"candidate_id": "cand-a", "summary": "r2", "tree_id": "t-a"},
                    actor=_AGENT_A,
                )
            ).status
            is CommandStatus.ACCEPTED
        )

        adapter.release.set()
        adapter.should_block = False
        assert daemon.evaluation_coordinator.wait_idle(timeout_s=5.0)

        proj = daemon.bus.state_store.projections(run_id)
        assert proj.evaluation.requests[ev1]["status"] == "superseded"
        assert proj.evaluation.latest_eval_id is None
        assert proj.run_state.status == "running"

        # 4. Worker crash emits evaluation.failed and restores running!
        adapter.raise_worker_error = True
        req2 = daemon.bus.dispatch(
            _env(
                run_id,
                18,
                "evaluation.request",
                {"category": "artifact", "candidate_ids": ["cand-a"]},
            )
        )
        assert req2.status is CommandStatus.ACCEPTED
        ev2 = req2.result["eval_id"]
        assert daemon.evaluation_coordinator.wait_idle(timeout_s=5.0)
        proj2 = daemon.bus.state_store.projections(run_id)
        assert proj2.evaluation.requests[ev2]["status"] == "failed"
        assert proj2.run_state.status == "running"
    finally:
        daemon.close()
        storage.close()


def test_truth_wins_ranks_by_configured_metric_and_view_cwd_overrides_default_workdir(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    (src / "eval").mkdir(parents=True)
    (src / "eval" / "score.py").write_text(
        (
            "import json\n"
            "val = float(open('score.txt', encoding='utf-8').read().strip())\n"
            "print(json.dumps({'passed': True, 'metrics': {'lb_score': val}}))\n"
        ),
        encoding="utf-8",
    )
    (src / "score.txt").write_text("0.5\n", encoding="utf-8")

    ws = FakeWorkspaceAdapter(tmp_path / "ws")
    storage = SqliteStorageAdapter(tmp_path / "store")
    captured_timeouts: list[float] = []

    class _CapturingAdapter(DeterministicVerifierAdapter):
        def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
            captured_timeouts.append(request.timeout_seconds)
            return super().evaluate(request)

    adapter = _CapturingAdapter(snapshot_reader=ws, storage=storage, runner=InProcessRunner())
    daemon = SwarmDaemon(
        storage=storage,
        session_port=FakeSessionAdapter(),
        drivers={"fake": FakeHarnessDriver("fake")},
        evaluators={"eval:deterministic": adapter},
        workspace=ws,
        async_evaluations=False,
    )
    run_id = RunId("r-tw-metric")
    profile = {
        "id": "metric_rank",
        "version": 1,
        "allowed_paths": ["score.txt"],
        "protected_paths": ["eval/**"],
        "limits": {"timeout_seconds": 120.0},
        "scoring": {
            "policy": "metric_threshold",
            "primary_metric": "lb_score",
            "primary_metric_direction": "maximize",
            "min_value": 0.80,
        },
        "artifact_checks": [
            {
                "id": "01_score",
                "kind": "script.run",
                "script": "eval/score.py",
                "metric_key": "lb_score",
                "min_metric": 0.80,
            }
        ],
    }

    try:
        d = daemon.bus.dispatch
        assert (
            d(
                _env(
                    run_id,
                    1,
                    "run.create",
                    {
                        "aim": "Metric rank",
                        "approval_mode": "autonomous",
                        "working_dir": str(src),
                    },
                )
            ).status
            is CommandStatus.ACCEPTED
        )
        assert d(_env(run_id, 2, "workspace.init", {"source": str(src)})).status is (
            CommandStatus.ACCEPTED
        )
        assert d(_env(run_id, 3, "workspace.isolate", {"agent_id": "agent-a"})).status is (
            CommandStatus.ACCEPTED
        )
        assert d(_env(run_id, 4, "workspace.isolate", {"agent_id": "agent-b"})).status is (
            CommandStatus.ACCEPTED
        )
        assert d(_env(run_id, 5, "objective.propose", {"statement": "Beat 0.80"})).status is (
            CommandStatus.ACCEPTED
        )
        assert (
            d(
                _env(
                    run_id,
                    6,
                    "config.propose",
                    {
                        "topology": "mesh",
                        "interaction": "independent_exploration",
                        "decision": "truth_wins",
                        "decision_config": {"score_key": "lb_score", "direction": "maximize"},
                        "agents": [
                            {
                                "agent_id": "agent-a",
                                "harness": "fake",
                                "model": "m1",
                                "options": {"cwd": str(src)},
                            },
                            {
                                "agent_id": "agent-b",
                                "harness": "fake",
                                "model": "m1",
                                "options": {"cwd": str(src)},
                            },
                        ],
                        "evaluators": [
                            {
                                "evaluator_id": "eval:deterministic",
                                "usage": "both",
                                "profile": profile,
                            }
                        ],
                    },
                )
            ).status
            is CommandStatus.ACCEPTED
        )

        # Pre-assigned isolated views should take precedence over the default run working_dir.
        proj = daemon.bus.state_store.projections(run_id)
        assert (
            proj.roster.agents["agent-a"].options["cwd"] == proj.workspace.views["agent-a"]["path"]
        )
        assert (
            proj.roster.agents["agent-b"].options["cwd"] == proj.workspace.views["agent-b"]["path"]
        )

        # Publish two passing candidates: agent-a=0.82, agent-b=0.87 -> truth_wins picks agent-b!
        ws.write_file(run_id, "agent-agent-a", "score.txt", "0.82\n")
        assert (
            d(_env(run_id, 7, "tree.commit", {"tree_id": "agent-agent-a", "message": "a"})).status
            is CommandStatus.ACCEPTED
        )
        assert (
            d(
                _env(
                    run_id,
                    8,
                    "candidate.publish",
                    {"candidate_id": "cand-a", "summary": "0.82", "tree_id": "agent-agent-a"},
                    actor=_AGENT_A,
                )
            ).status
            is CommandStatus.ACCEPTED
        )

        ws.write_file(run_id, "agent-agent-b", "score.txt", "0.87\n")
        assert (
            d(_env(run_id, 9, "tree.commit", {"tree_id": "agent-agent-b", "message": "b"})).status
            is CommandStatus.ACCEPTED
        )
        assert (
            d(
                _env(
                    run_id,
                    10,
                    "candidate.publish",
                    {"candidate_id": "cand-b", "summary": "0.87", "tree_id": "agent-agent-b"},
                    actor=Actor(kind=ActorKind.SWARM_AGENT, id="agent-b"),
                )
            ).status
            is CommandStatus.ACCEPTED
        )

        ev = d(
            _env(
                run_id,
                11,
                "evaluation.request",
                {"category": "artifact", "candidate_ids": ["cand-a", "cand-b"]},
            )
        )
        assert ev.status is CommandStatus.ACCEPTED
        assert captured_timeouts and captured_timeouts[-1] == pytest.approx(120.0)

        dec = d(_env(run_id, 12, "decision.request", {"candidate_ids": ["cand-a", "cand-b"]}))
        assert dec.status is CommandStatus.ACCEPTED
        latest = daemon.bus.state_store.projections(run_id).control.latest_decision
        assert latest is not None and latest.accepted is True
        assert latest.selected_candidate_id == "cand-b"
    finally:
        daemon.close()
        storage.close()
