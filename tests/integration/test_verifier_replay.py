"""Integration tests for Phase 5: replay/legacy compatibility, opt-in triggers, and UX parity."""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from swarmh.adapters.evaluator_deterministic import (
    DeterministicVerifierAdapter,
    InProcessRunner,
)
from swarmh.adapters.evaluator_document import DocumentRulesEvaluator, InMemoryDocuments
from swarmh.adapters.evaluator_fake import FakeEvaluatorAdapter
from swarmh.adapters.evaluator_shell import ShellEvaluatorAdapter
from swarmh.adapters.harness_fake import FakeHarnessDriver
from swarmh.adapters.session_fake import FakeSessionAdapter
from swarmh.adapters.storage_sqlite import SqliteStorageAdapter
from swarmh.adapters.workspace_fake import FakeWorkspaceAdapter
from swarmh.clients.command_line import PaletteCommand, parse_palette
from swarmh.core.daemon import SwarmDaemon
from swarmh.core.domain import (
    Actor,
    ActorKind,
    CandidateId,
    CommandId,
    CommandStatus,
    Envelope,
    EnvelopeId,
    EvalId,
    EvaluationRequest,
    EvaluationResult,
    Event,
    EventId,
    PrimitiveMode,
    RunId,
)
from swarmh.core.kernel import (
    ManualClock,
    ReadOnlyPluginContext,
    ReplayEngine,
    load_projection_set,
)
from swarmh.plugins.policy.rule_table import (
    PolicyRule,
    RuleTableControlPolicy,
    evaluate_rule_table,
)
from swarmh.sdk.surface import load_surface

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


class _SpyDeterministicAdapter(DeterministicVerifierAdapter):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.calls = 0
        self.started = threading.Event()
        self.release = threading.Event()
        self.should_block = False
        self.raise_worker_error = False

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        self.calls += 1
        if self.should_block:
            self.started.set()
            self.release.wait(timeout=5.0)
        if self.raise_worker_error:
            msg = "simulated worker error"
            raise RuntimeError(msg)
        return super().evaluate(request)


def _profile() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "id": "phase5_replay_profile",
        "version": 1,
        "allowed_paths": ["result.json"],
        "protected_paths": ["tests/**"],
        "scoring": {"policy": "all_required"},
        "limits": {"max_files": 50, "max_file_bytes": 65536, "timeout_seconds": 10.0},
        "run_checks": [
            {"id": "00_publishers", "kind": "run.min_publishers", "min": 1},
        ],
        "artifact_checks": [
            {"id": "01_exists", "kind": "file.exists", "path": "result.json"},
            {"id": "02_valid", "kind": "json.valid", "path": "result.json"},
            {"id": "03_answer", "kind": "json.has_key", "path": "result.json", "key": "answer"},
        ],
    }


def test_legacy_pre_verifier_snapshot_and_log_replay_identical(tmp_path: Path) -> None:
    """Replaying a legacy pre-verifier log & legacy snapshot produces identical projections."""
    storage = SqliteStorageAdapter(tmp_path / "runs")
    daemon: SwarmDaemon | None = None
    try:
        sessions = FakeSessionAdapter()
        fake_eval = FakeEvaluatorAdapter(
            evaluator_id="eval:fake",
            default_score=0.9,
            default_satisfied=True,
        )
        daemon = SwarmDaemon(
            storage=storage,
            session_port=sessions,
            drivers={"fake": FakeHarnessDriver("fake")},
            evaluators={"eval:fake": fake_eval},
            default_evaluator_id="eval:fake",
        )
        run_id = RunId("run_legacy_replay")
        d = daemon.bus.dispatch
        assert (
            d(
                _env(run_id, 1, "run.create", {"aim": "Legacy run", "approval_mode": "autonomous"})
            ).status
            is CommandStatus.ACCEPTED
        )
        assert (
            d(_env(run_id, 2, "objective.propose", {"statement": "Deliver cand-a"})).status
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
                        "evaluators": [{"evaluator_id": "eval:fake", "kind": "fake"}],
                    },
                )
            ).status
            is CommandStatus.ACCEPTED
        )
        assert (
            d(
                _env(
                    run_id,
                    4,
                    "candidate.publish",
                    {"candidate_id": "cand-a", "summary": "r1"},
                    actor=_AGENT_A,
                )
            ).status
            is CommandStatus.ACCEPTED
        )

        # Persist a legacy mid-stream snapshot lacking Phase 3 checkpoint fields.
        mid_proj = daemon.bus.state_store.projections(run_id)
        mid_seq = mid_proj.at_seq
        legacy_eval_dict = mid_proj.evaluation.to_dict()
        for new_field in ("checkpoints", "pending_checkpoints", "latest_checkpoint_id"):
            legacy_eval_dict.pop(new_field, None)
        for name, data in mid_proj.as_projection_map().items():
            payload = legacy_eval_dict if name == "evaluation" else data
            storage.save_projection(run_id, name, payload)

        # Reload legacy snapshot and verify safe defaults.
        loaded_mid = load_projection_set(storage, run_id)
        assert loaded_mid is not None
        assert loaded_mid.at_seq == mid_seq
        assert dict(loaded_mid.evaluation.checkpoints) == {}
        assert dict(loaded_mid.evaluation.pending_checkpoints) == {}
        assert loaded_mid.evaluation.latest_checkpoint_id is None

        # Continue the run through evaluation, decision, and termination.
        assert (
            d(_env(run_id, 5, "evaluation.request", {"category": "artifact"})).status
            is CommandStatus.ACCEPTED
        )
        assert d(_env(run_id, 6, "decision.request", {})).status is CommandStatus.ACCEPTED
        assert (
            d(
                _env(
                    run_id,
                    7,
                    "run.terminate",
                    {"outcome": "accepted", "selected_candidate_id": "cand-a"},
                )
            ).status
            is CommandStatus.ACCEPTED
        )
        live_final = daemon.bus.state_store.projections(run_id)

        # Replay from seq 0 and from the legacy mid-stream snapshot: must match identically.
        engine = ReplayEngine(storage)
        from_zero = engine.replay(run_id, after_seq=0)
        from_mid = engine.replay(run_id, after_seq=mid_seq, base_snapshot=loaded_mid)
        assert from_mid.used_snapshot is True
        assert from_zero.projections.to_dict() == live_final.to_dict()
        assert from_mid.projections.to_dict() == live_final.to_dict()
    finally:
        if daemon is not None:
            daemon.close()
        storage.close()


def test_verifier_event_log_replays_identically_with_zero_worker_invocations(
    tmp_path: Path,
) -> None:
    """Replaying checkpoints + failed + superseded + completed evals never invokes workers."""
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "result.json").write_text('{"answer": 42}', encoding="utf-8")

    storage = SqliteStorageAdapter(tmp_path / "runs")
    daemon: SwarmDaemon | None = None
    try:
        sessions = FakeSessionAdapter()
        ws = FakeWorkspaceAdapter(tmp_path / "ws")
        adapter = _SpyDeterministicAdapter(
            snapshot_reader=ws,
            runner=InProcessRunner(),
            storage=storage,
        )
        daemon = SwarmDaemon(
            storage=storage,
            session_port=sessions,
            drivers={"fake": FakeHarnessDriver("fake")},
            evaluators={"eval:deterministic": adapter},
            workspace=ws,
        )
        run_id = RunId("run_verifier_replay")
        d = daemon.bus.dispatch
        assert (
            d(
                _env(
                    run_id,
                    1,
                    "run.create",
                    {"aim": "Replay verifier", "approval_mode": "autonomous"},
                )
            ).status
            is CommandStatus.ACCEPTED
        )
        assert (
            d(_env(run_id, 2, "objective.propose", {"statement": "Valid JSON answer"})).status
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
                        "evaluators": [
                            {
                                "evaluator_id": "eval:deterministic",
                                "usage": "both",
                                "profile": _profile(),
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
        assert (
            d(_env(run_id, 5, "objective.approve", {"revision": 1})).status
            is CommandStatus.ACCEPTED
        )
        assert (
            d(_env(run_id, 6, "config.approve", {"revision": 1})).status is CommandStatus.ACCEPTED
        )
        assert (
            d(
                _env(
                    run_id,
                    7,
                    "tree.create",
                    {"name": "t-a", "base_ref": "base", "owner_agent_id": "agent-a"},
                )
            ).status
            is CommandStatus.ACCEPTED
        )
        assert (
            d(
                _env(
                    run_id,
                    8,
                    "candidate.publish",
                    {"candidate_id": "cand-a", "summary": "r1", "tree_id": "t-a"},
                    actor=_AGENT_A,
                )
            ).status
            is CommandStatus.ACCEPTED
        )

        # 1. Mid-run checkpoint.
        assert d(_env(run_id, 9, "evaluation.checkpoint", {})).status is CommandStatus.ACCEPTED
        assert daemon.evaluation_coordinator.wait_idle(timeout_s=5.0)

        # Take a mid-stream snapshot right after the checkpoint completed.
        mid_snap = daemon.bus.state_store.projections(run_id)
        mid_seq = mid_snap.at_seq
        assert mid_snap.evaluation.latest_checkpoint_id is not None

        # 2. In-flight superseded decision evaluation.
        adapter.should_block = True
        assert (
            d(
                _env(
                    run_id,
                    10,
                    "evaluation.request",
                    {"category": "artifact", "candidate_ids": ["cand-a"]},
                )
            ).status
            is CommandStatus.ACCEPTED
        )
        assert adapter.started.wait(timeout=3.0)
        ws.write_file(run_id, "t-a", "result.json", '{"answer": 99}')
        assert (
            d(_env(run_id, 11, "tree.commit", {"tree_id": "t-a", "message": "r2"})).status
            is CommandStatus.ACCEPTED
        )
        assert (
            d(
                _env(
                    run_id,
                    12,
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

        # 3. Worker failure -> evaluation.failed.
        adapter.raise_worker_error = True
        assert (
            d(
                _env(
                    run_id,
                    13,
                    "evaluation.request",
                    {"category": "artifact", "candidate_ids": ["cand-a"]},
                )
            ).status
            is CommandStatus.ACCEPTED
        )
        assert daemon.evaluation_coordinator.wait_idle(timeout_s=5.0)

        # 4. Clean passing decision evaluation -> truth_wins accepts -> terminate.
        adapter.raise_worker_error = False
        assert (
            d(
                _env(
                    run_id,
                    14,
                    "evaluation.request",
                    {"category": "artifact", "candidate_ids": ["cand-a"]},
                )
            ).status
            is CommandStatus.ACCEPTED
        )
        assert daemon.evaluation_coordinator.wait_idle(timeout_s=5.0)
        assert d(_env(run_id, 15, "decision.request", {})).status is CommandStatus.ACCEPTED
        assert (
            d(
                _env(
                    run_id,
                    16,
                    "run.terminate",
                    {"outcome": "accepted", "selected_candidate_id": "cand-a"},
                )
            ).status
            is CommandStatus.ACCEPTED
        )

        live_final = daemon.bus.state_store.projections(run_id)
        calls_before_replay = adapter.calls
        assert calls_before_replay >= 4

        # Verify event log actually contains the full verifier lifecycle.
        event_types = {e.type for e in storage.load_events(run_id, after_seq=0)}
        assert {
            "evaluation.checkpoint.requested",
            "evaluation.checkpoint.completed",
            "evaluation.requested",
            "evaluation.superseded",
            "evaluation.failed",
            "evaluation.completed",
        } <= event_types

        # Replay from seq 0 and from mid-stream snapshot: identical projections, ZERO worker calls!
        engine = ReplayEngine(storage)
        from_zero = engine.replay(run_id, after_seq=0)
        from_mid = engine.replay(run_id, after_seq=mid_seq, base_snapshot=mid_snap)
        assert from_mid.used_snapshot is True
        assert from_zero.projections.to_dict() == live_final.to_dict()
        assert from_mid.projections.to_dict() == live_final.to_dict()
        assert adapter.calls == calls_before_replay
    finally:
        if daemon is not None:
            daemon.close()
        storage.close()


def test_opt_in_rule_table_checkpoint_triggers_debounce_skip_and_no_recursion() -> None:
    """Opt-in checkpoint triggers debounce bursts, skip unchanged state, and never recurse."""
    clock = ManualClock()
    run_id = RunId("run_optin_triggers")

    def _make_state(
        *,
        at_seq: int,
        candidates: dict[str, dict[str, Any]],
        pending_checkpoints: dict[str, Any] | None = None,
        checkpoints: dict[str, Any] | None = None,
        latest_checkpoint_id: str | None = None,
    ) -> dict[str, Any]:
        return {
            "run_id": str(run_id),
            "at_seq": at_seq,
            "status": "running",
            "approved_objective_revision": 1,
            "active_agents": ["agent-a", "agent-b"],
            "evaluators": [
                {
                    "evaluator_id": "eval:deterministic",
                    "usage": "checkpoints_only",
                    "spec_digest": "sha256:spec_v1",
                }
            ],
            "candidates": candidates,
            "workspace_trees": {"t-a": "sha_1"},
            "pending_checkpoints": pending_checkpoints or {},
            "checkpoints": checkpoints or {},
            "latest_checkpoint_id": latest_checkpoint_id,
        }

    def _ev(seq: int, etype: str, payload: dict[str, Any] | None = None) -> Event:
        return Event(
            event_id=EventId(f"ev_{seq}"),
            run_id=run_id,
            seq=seq,
            timestamp=clock.now().isoformat(),
            actor=_AGENT_A,
            type=etype,
            payload=payload or {},
        )

    # 1. Default RuleTableControlPolicy (opt-in OFF) NEVER proposes evaluation.checkpoint.
    default_policy = RuleTableControlPolicy()
    ctx0 = ReadOnlyPluginContext(
        run_id=run_id,
        phase_id=None,
        clock=clock,
        state=_make_state(
            at_seq=10,
            candidates={"cand-a": {"current_revision": 1, "tree_commit": "sha_1"}},
        ),
    )
    default_policy.on_activate(ctx0, {})
    assert (
        default_policy.on_event(ctx0, _ev(10, "candidate.published", {"candidate_id": "cand-a"}))
        == ()
    )
    assert default_policy.on_event(ctx0, _ev(11, "tree.merged", {"tree_id": "t-a"})) == ()
    assert default_policy.on_event(ctx0, _ev(12, "deadline.reached", {"kind": "periodic"})) == ()

    # 2. Opt-in enabled with debounce_seconds=10.0 and skip_unchanged=True.
    policy = RuleTableControlPolicy()
    policy.on_activate(
        ctx0,
        {
            "checkpoint_triggers": {
                "enabled": True,
                "events": ["candidate.published", "tree.merged", "deadline.reached"],
                "debounce_seconds": 10.0,
                "skip_unchanged": True,
            }
        },
    )

    # First publish triggers a checkpoint proposal with valid evaluation.checkpoint params only.
    eff1 = policy.on_event(ctx0, _ev(10, "candidate.published", {"candidate_id": "cand-a"}))
    assert len(eff1) == 1
    assert eff1[0].primitive.name == "evaluation.checkpoint"  # type: ignore[union-attr]
    assert "reason" not in eff1[0].primitive.params  # type: ignore[union-attr]

    # Burst publish 2s later with new candidate is debounced!
    clock.advance(2.0)
    ctx_burst = ReadOnlyPluginContext(
        run_id=run_id,
        phase_id=None,
        clock=clock,
        state=_make_state(
            at_seq=12,
            candidates={
                "cand-a": {"current_revision": 1, "tree_commit": "sha_1"},
                "cand-b": {"current_revision": 1, "tree_commit": "sha_2"},
            },
        ),
    )
    assert (
        policy.on_event(ctx_burst, _ev(12, "candidate.published", {"candidate_id": "cand-b"})) == ()
    )

    # After debounce window passes (clock +15s), changed candidates trigger a new checkpoint.
    clock.advance(15.0)
    eff2 = policy.on_event(ctx_burst, _ev(13, "candidate.published", {"candidate_id": "cand-b"}))
    assert len(eff2) == 1
    assert eff2[0].primitive.name == "evaluation.checkpoint"  # type: ignore[union-attr]

    # After another +15s, deadline.reached with unchanged state is skipped!
    clock.advance(15.0)
    assert policy.on_event(ctx_burst, _ev(14, "deadline.reached", {"kind": "periodic"})) == ()

    # Pending checkpoint suppresses even when state changed and debounce expired.
    clock.advance(15.0)
    ctx_pending = ReadOnlyPluginContext(
        run_id=run_id,
        phase_id=None,
        clock=clock,
        state=_make_state(
            at_seq=15,
            candidates={
                "cand-a": {"current_revision": 2, "tree_commit": "sha_3"},
                "cand-b": {"current_revision": 1, "tree_commit": "sha_2"},
            },
            pending_checkpoints={"cp_0001": {"eval_id": "cp_0001"}},
        ),
    )
    assert (
        policy.on_event(ctx_pending, _ev(15, "candidate.published", {"candidate_id": "cand-a"}))
        == ()
    )

    # 3. Hard anti-recursion rule: checkpoint events NEVER trigger another checkpoint,
    # even with a wildcard PolicyRule explicitly proposing evaluation.checkpoint!
    wildcard_rule = PolicyRule(
        name="bad_recursive_rule",
        event_type="*",
        actions=({"primitive": "evaluation.checkpoint", "params": {}},),
    )
    for cp_etype in ("evaluation.checkpoint.requested", "evaluation.checkpoint.completed"):
        assert evaluate_rule_table((wildcard_rule,), ctx_burst.state, _ev(20, cp_etype)) == ()
        assert policy.on_event(ctx_burst, _ev(20, cp_etype)) == ()


def test_command_line_checkpoint_shortcut_and_existing_adapters_unchanged(tmp_path: Path) -> None:
    """Verify palette `checkpoint` shortcut and unchanged fake/shell/document adapter behavior."""
    surface = load_surface()
    assert parse_palette("checkpoint", surface) == PaletteCommand("evaluation.checkpoint", {})
    assert parse_palette("checkpoint mid-run health", surface) == PaletteCommand(
        "evaluation.checkpoint", {"reason": "mid-run health"}
    )

    run_id = RunId("run_legacy_adapters")

    # 1. FakeEvaluatorAdapter unchanged.
    fake = FakeEvaluatorAdapter(
        evaluator_id="eval:fake",
        default_score=0.8,
        default_satisfied=True,
    )
    fake_res = fake.evaluate(
        EvaluationRequest(
            eval_id=EvalId("ev_1"),
            run_id=run_id,
            category="artifact",
            candidate_ids=(CandidateId("c1"),),
            evaluator_id="eval:fake",
            candidate_authors={"c1": "agent-a"},
        )
    )
    assert fake_res.artifact["constraints_satisfied"]["c1"] is True

    # 2. ShellEvaluatorAdapter unchanged.
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    (base_dir / "check.py").write_text("print('{\"composite\": 1.0}')\n", encoding="utf-8")
    shell = ShellEvaluatorAdapter(
        [sys.executable, "check.py"],
        evaluator_id="eval:shell",
        default_base_dir=base_dir,
    )
    shell_res = shell.evaluate(
        EvaluationRequest(
            eval_id=EvalId("ev_2"),
            run_id=run_id,
            category="artifact",
            candidate_ids=(CandidateId("c1"),),
            evaluator_id="eval:shell",
            candidate_authors={"c1": "agent-a"},
        )
    )
    assert shell_res.artifact["constraints_satisfied"]["c1"] is True

    # 3. DocumentRulesEvaluator unchanged.
    docs = InMemoryDocuments({"draft.md": "# Report\n\n## Summary\nEverything works.\n"})
    doc_eval = DocumentRulesEvaluator(
        docs,
        required_headings=("## Summary",),
        evaluator_id="eval:document_rules",
    )
    doc_res = doc_eval.evaluate(
        EvaluationRequest(
            eval_id=EvalId("ev_3"),
            run_id=run_id,
            category="artifact",
            candidate_ids=(CandidateId("c1"),),
            evaluator_id="eval:document_rules",
            candidate_authors={"c1": "agent-a"},
            metadata={"candidate_history": {"c1": [{"revision": 1, "artifact_ref": "draft.md"}]}},
        )
    )
    assert doc_res.artifact["constraints_satisfied"]["c1"] is True
