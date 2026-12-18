"""Integration tests for Phase 3 mid-run deterministic checkpoints & isolation guarantees."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

from swarmh.adapters.evaluator_deterministic import (
    DeterministicVerifierAdapter,
    InProcessRunner,
)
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
)
from swarmh.sdk.run_config import resolve_start_config

pytestmark = pytest.mark.integration

_USER = Actor(kind=ActorKind.USER, id="u1")
_AGENT_A = Actor(kind=ActorKind.SWARM_AGENT, id="agent-a")
_AGENT_B = Actor(kind=ActorKind.SWARM_AGENT, id="agent-b")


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


class _BlockingDeterministicAdapter(DeterministicVerifierAdapter):
    """Test double that pauses `evaluate()` on a threading.Event to prove non-blocking flow."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.started = threading.Event()
        self.release = threading.Event()
        self.should_block = False

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        if self.should_block:
            self.started.set()
            self.release.wait(timeout=5.0)
        return super().evaluate(request)


def _setup_active_run(
    daemon: SwarmDaemon,
    run_id: RunId,
    src_dir: Path,
    profile: dict[str, Any],
    *,
    usage: str = "checkpoints_only",
) -> None:
    d = daemon.bus.dispatch
    assert (
        d(
            _env(run_id, 1, "run.create", {"aim": "Checkpoint test", "approval_mode": "autonomous"})
        ).status
        is CommandStatus.ACCEPTED
    )
    assert (
        d(_env(run_id, 2, "objective.propose", {"statement": "Deliver result.json"})).status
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
                    "decision": "majority",
                    "agents": [
                        {"agent_id": "agent-a", "harness": "fake", "model": "m1"},
                        {"agent_id": "agent-b", "harness": "fake", "model": "m1"},
                    ],
                    "evaluators": [
                        {
                            "evaluator_id": "eval:deterministic",
                            "usage": usage,
                            "profile": profile,
                        }
                    ],
                },
            )
        ).status
        is CommandStatus.ACCEPTED
    )
    assert (
        d(_env(run_id, 4, "workspace.init", {"source": str(src_dir)})).status
        is CommandStatus.ACCEPTED
    )


def test_checkpoints_only_preserves_launch_defaults_in_run_config() -> None:
    cfg = resolve_start_config(
        file_config={
            "agents": [{"agent_id": "a1", "harness": "fake", "model": "m1"}],
            "evaluators": [
                {
                    "evaluator_id": "eval:deterministic",
                    "usage": "checkpoints_only",
                    "profile": {
                        "id": "p1",
                        "version": 1,
                        "run_checks": [{"id": "pubs", "kind": "run.min_publishers", "min": 1}],
                    },
                }
            ],
        }
    )
    # Must NOT flip default decision to best_of_n!
    assert cfg.decision == "majority"
    assert cfg.evaluators is not None and len(cfg.evaluators) == 1
    assert not any(d["severity"] == "error" for d in cfg.diagnostics)


def test_midrun_checkpoint_nonblocking_staleness_coalescing_and_isolation(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "result.json").write_text("{}", encoding="utf-8")

    ws = FakeWorkspaceAdapter(tmp_path / "ws")
    storage = SqliteStorageAdapter(tmp_path / "store")
    adapter = _BlockingDeterministicAdapter(
        snapshot_reader=ws,
        storage=storage,
        runner=InProcessRunner(),
    )
    daemon = SwarmDaemon(
        storage=storage,
        session_port=FakeSessionAdapter(),
        drivers={"fake": FakeHarnessDriver("fake")},
        evaluators={"eval:deterministic": adapter},
        workspace=ws,
        async_evaluations=True,
    )
    run_id = RunId("r-cp-async")
    profile = {
        "id": "answer",
        "version": 1,
        "allowed_paths": ["result.json"],
        "run_checks": [{"id": "pubs", "kind": "run.min_publishers", "min": 1}],
        "artifact_checks": [
            {"id": "01_valid", "kind": "json.valid", "path": "result.json"},
            {"id": "02_answer", "kind": "json.has_key", "path": "result.json", "key": "answer"},
        ],
    }

    try:
        _setup_active_run(daemon, run_id, src, profile)

        # 1. Pre-publication checkpoint evaluates run_checks without blocking or changing status.
        cp0 = daemon.bus.dispatch(_env(run_id, 10, "evaluation.checkpoint", {}))
        assert cp0.status is CommandStatus.ACCEPTED
        assert cp0.result["status"] == "pending"
        assert daemon.evaluation_coordinator.wait_idle(timeout_s=5.0)
        proj = daemon.bus.state_store.projections(run_id)
        assert proj.run_state.status == "running"
        assert proj.evaluation.latest_eval_id is None
        assert proj.evaluation.latest_checkpoint_id == cp0.result["eval_id"]
        cp0_rec = proj.evaluation.checkpoints[cp0.result["eval_id"]]
        assert cp0_rec["checkpoint"]["run_report"]["verdict"] == "fail"

        # 2. Usage enforcement: evaluation.request on checkpoints_only MUST be rejected.
        bad_req = daemon.bus.dispatch(
            _env(
                run_id,
                11,
                "evaluation.request",
                {"category": "artifact", "evaluator_id": "eval:deterministic"},
            )
        )
        assert bad_req.status is CommandStatus.REJECTED
        assert bad_req.error_code == "evaluator_usage_mismatch"

        # 3. Publish candidate B r1 via git tree commit.
        assert (
            daemon.bus.dispatch(
                _env(
                    run_id,
                    12,
                    "tree.create",
                    {"name": "cand-b-tree", "base_ref": "base", "owner_agent_id": "agent-b"},
                )
            ).status
            is CommandStatus.ACCEPTED
        )
        ws.write_file(run_id, "cand-b-tree", "result.json", "{}")
        assert (
            daemon.bus.dispatch(
                _env(run_id, 13, "tree.commit", {"tree_id": "cand-b-tree", "message": "r1"})
            ).status
            is CommandStatus.ACCEPTED
        )
        assert (
            daemon.bus.dispatch(
                _env(
                    run_id,
                    14,
                    "candidate.publish",
                    {"candidate_id": "cand-b", "summary": "r1", "tree_id": "cand-b-tree"},
                    actor=_AGENT_B,
                )
            ).status
            is CommandStatus.ACCEPTED
        )

        # 4. Block worker, trigger checkpoint -> returns immediately as pending!
        adapter.should_block = True
        cp1 = daemon.bus.dispatch(_env(run_id, 15, "evaluation.checkpoint", {}))
        assert cp1.status is CommandStatus.ACCEPTED
        cp1_id = cp1.result["eval_id"]
        assert cp1.result["status"] == "pending"
        assert adapter.started.wait(timeout=3.0)

        # Identical concurrent checkpoint coalesces to cp1_id.
        cp1_dup = daemon.bus.dispatch(_env(run_id, 16, "evaluation.checkpoint", {}))
        assert cp1_dup.status is CommandStatus.ACCEPTED
        assert cp1_dup.result["coalesced"] is True
        assert cp1_dup.result["eval_id"] == cp1_id

        # While worker is blocked, agent-b publishes r2 freely (bus unblocked & status=running!).
        assert daemon.bus.state_store.projections(run_id).run_state.status == "running"
        ws.write_file(run_id, "cand-b-tree", "result.json", '{"answer": 42}')
        assert (
            daemon.bus.dispatch(
                _env(run_id, 17, "tree.commit", {"tree_id": "cand-b-tree", "message": "r2"})
            ).status
            is CommandStatus.ACCEPTED
        )
        assert (
            daemon.bus.dispatch(
                _env(
                    run_id,
                    18,
                    "candidate.publish",
                    {"candidate_id": "cand-b", "summary": "r2", "tree_id": "cand-b-tree"},
                    actor=_AGENT_B,
                )
            ).status
            is CommandStatus.ACCEPTED
        )

        # Conflicting checkpoint request while cp1 is in-flight is rejected as checkpoint_busy.
        cp_busy = daemon.bus.dispatch(_env(run_id, 19, "evaluation.checkpoint", {}))
        assert cp_busy.status is CommandStatus.REJECTED
        assert cp_busy.error_code == "checkpoint_busy"

        # 5. Release worker -> cp1 completes with r1 findings, labeled superseded_by_r2 in show!
        adapter.release.set()
        adapter.should_block = False
        assert daemon.evaluation_coordinator.wait_idle(timeout_s=5.0)

        show = daemon.bus.dispatch(_env(run_id, 20, "evaluation.show", {"eval_id": cp1_id}))
        assert show.status is CommandStatus.ACCEPTED
        assert show.result["purpose"] == "checkpoint"
        assert show.result["status"] == "complete"
        rows = show.result["result"]["checkpoint"]["progress"]["candidates"]
        assert len(rows) == 1
        assert rows[0]["subject_id"] == "cand-b"
        assert rows[0]["observed_revision"] == 1
        assert rows[0]["current_revision"] == 2
        assert rows[0]["freshness"] == "superseded_by_r2"
        assert rows[0]["verdict"] == "fail"

        # Run state, decisions, and latest_eval_id remain completely untouched!
        final_proj = daemon.bus.state_store.projections(run_id)
        assert final_proj.run_state.status == "running"
        assert final_proj.evaluation.latest_eval_id is None
        assert final_proj.control.decisions == ()
    finally:
        daemon.close()
        storage.close()


def test_agent_default_permission_quota_and_operator_only_redaction(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "result.json").write_text('{"answer": 42, "hidden_secret": "gold"}', encoding="utf-8")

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
        max_checkpoints_per_run=2,
    )
    run_id = RunId("r-cp-acl")
    profile = {
        "id": "hidden_check",
        "version": 1,
        "allowed_paths": ["result.json"],
        "artifact_checks": [
            {"id": "01_pub", "kind": "json.has_key", "path": "result.json", "key": "answer"},
            {
                "id": "02_secret",
                "kind": "json.value_equals",
                "path": "result.json",
                "key": "hidden_secret",
                "expected": "gold",
                "visibility": "operator_only",
            },
        ],
    }

    try:
        _setup_active_run(daemon, run_id, src, profile)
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
        assert (
            daemon.bus.dispatch(
                _env(
                    run_id,
                    11,
                    "candidate.publish",
                    {"candidate_id": "cand-a", "summary": "v1", "tree_id": "t-a"},
                    actor=_AGENT_A,
                )
            ).status
            is CommandStatus.ACCEPTED
        )

        # swarm_agent CAN invoke evaluation.checkpoint by default!
        cp = daemon.bus.dispatch(_env(run_id, 12, "evaluation.checkpoint", {}, actor=_AGENT_A))
        assert cp.status is CommandStatus.ACCEPTED
        cp_id = cp.result["eval_id"]

        # swarm_agent viewing evaluation.show MUST NOT see operator_only details or blob refs!
        agent_show = daemon.bus.dispatch(
            _env(run_id, 13, "evaluation.show", {"eval_id": cp_id}, actor=_AGENT_A)
        )
        assert agent_show.status is CommandStatus.ACCEPTED
        dumped = json.dumps(dict(agent_show.result))
        assert "02_secret" not in dumped
        assert "eval_private" not in dumped
        assert "private_findings" not in agent_show.result["result"]

        # user/operator viewing evaluation.show DOES receive private_findings!
        user_show = daemon.bus.dispatch(
            _env(run_id, 14, "evaluation.show", {"eval_id": cp_id}, actor=_USER)
        )
        assert user_show.status is CommandStatus.ACCEPTED
        priv = user_show.result["result"]["private_findings"]
        assert priv["cand-a"][0]["check_id"] == "02_secret"

        # Quota enforcement: 2nd succeeds, 3rd rejected.
        assert (
            daemon.bus.dispatch(
                _env(run_id, 15, "evaluation.checkpoint", {}, actor=_AGENT_A)
            ).status
            is CommandStatus.ACCEPTED
        )
        third = daemon.bus.dispatch(_env(run_id, 16, "evaluation.checkpoint", {}, actor=_AGENT_A))
        assert third.status is CommandStatus.REJECTED
        assert third.error_code == "checkpoint_quota_exceeded"
    finally:
        daemon.close()
        storage.close()


def test_crash_recovery_requeues_pending_checkpoint_and_deduplicates_completion(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "result.json").write_text('{"answer": 7}', encoding="utf-8")

    ws = FakeWorkspaceAdapter(tmp_path / "ws")
    storage = SqliteStorageAdapter(tmp_path / "store")
    run_id = RunId("r-cp-crash")
    profile = {
        "id": "crash_test",
        "version": 1,
        "allowed_paths": ["result.json"],
        "run_checks": [{"id": "pubs", "kind": "run.min_publishers", "min": 0}],
        "artifact_checks": [{"id": "01_valid", "kind": "json.valid", "path": "result.json"}],
    }

    # Boot 1: commit checkpoint with auto_execute_evaluations=False (simulating crash after
    # enqueue/commit and before terminal result commits, with empty pending outbox!).
    try:
        adapter1 = DeterministicVerifierAdapter(
            snapshot_reader=ws, storage=storage, runner=InProcessRunner()
        )
        daemon1 = SwarmDaemon(
            storage=storage,
            session_port=FakeSessionAdapter(),
            drivers={"fake": FakeHarnessDriver("fake")},
            evaluators={"eval:deterministic": adapter1},
            workspace=ws,
            auto_execute_evaluations=False,
            async_evaluations=False,
        )
        try:
            _setup_active_run(daemon1, run_id, src, profile)
            cp = daemon1.bus.dispatch(_env(run_id, 10, "evaluation.checkpoint", {}))
            assert cp.status is CommandStatus.ACCEPTED
            cp_id = cp.result["eval_id"]
            assert (
                cp_id in daemon1.bus.state_store.projections(run_id).evaluation.pending_checkpoints
            )
            assert cp_id not in daemon1.bus.state_store.projections(run_id).evaluation.checkpoints
        finally:
            daemon1.close()

        # Boot 2: fresh daemon recovers the pending checkpoint from EvaluationProjection!
        adapter2 = DeterministicVerifierAdapter(
            snapshot_reader=ws, storage=storage, runner=InProcessRunner()
        )
        daemon2 = SwarmDaemon(
            storage=storage,
            session_port=FakeSessionAdapter(),
            drivers={"fake": FakeHarnessDriver("fake")},
            evaluators={"eval:deterministic": adapter2},
            workspace=ws,
            auto_execute_evaluations=True,
            async_evaluations=False,
        )
        try:
            proj = daemon2.bus.state_store.projections(run_id)
            assert cp_id in proj.evaluation.checkpoints
            assert cp_id not in proj.evaluation.pending_checkpoints
            assert proj.evaluation.checkpoints[cp_id]["status"] in {"complete", "waiting"}

            # Duplicate terminal delivery is rejected and never writes a second completion event.
            dup = daemon2.bus.dispatch(
                _env(
                    run_id,
                    99,
                    "evaluation.completed",
                    {
                        "eval_id": cp_id,
                        "category": "process",
                        "at_seq": 10,
                        "purpose": "checkpoint",
                    },
                    actor=Actor(kind=ActorKind.SERVICE, id="evaluator_service"),
                )
            )
            assert dup.status is CommandStatus.REJECTED
            assert dup.error_code == "duplicate_completion"
            completed_events = [
                e
                for e in storage.load_events(run_id)
                if e.type == "evaluation.checkpoint.completed" and e.payload.get("eval_id") == cp_id
            ]
            assert len(completed_events) == 1
        finally:
            daemon2.close()
    finally:
        storage.close()
