"""End-to-end M5 integration tests: aim -> intake -> >=2 phases -> eval -> decision -> terminate."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from swarm_harness.adapters.evaluator_fake import FakeEvaluatorAdapter
from swarm_harness.adapters.evaluator_shell import ShellEvaluatorAdapter
from swarm_harness.adapters.harness_codex import CodexHarnessDriver
from swarm_harness.adapters.session_fake import FakeSessionAdapter
from swarm_harness.adapters.storage_sqlite import SqliteStorageAdapter
from swarm_harness.core.daemon import SwarmDaemon
from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandStatus,
    Envelope,
    EnvelopeId,
    FinalRunReport,
    IntakeConfig,
    PrimitiveMode,
    RunId,
)
from swarm_harness.core.kernel import ManualClock, ReplayEngine
from swarm_harness.core.planes.control import FINAL_REPORT_BLOB_KEY


def _env(
    run_id: RunId,
    seq: int,
    actor: Actor,
    primitive: str,
    params: dict[str, Any],
    *,
    mode: PrimitiveMode = PrimitiveMode.COMMAND,
) -> Envelope:
    return Envelope(
        envelope_id=EnvelopeId(f"env_{run_id}_{seq:04d}"),
        command_id=CommandId(f"cmd_{run_id}_{seq:04d}"),
        run_id=run_id,
        actor=actor,
        mode=mode,
        primitive=primitive,
        params=params,
    )


def _run_scripted_two_phase_loop(root_dir: Path) -> dict[str, Any]:
    codex_home = root_dir / "codex_home"
    codex_home.mkdir(parents=True)
    ws = root_dir / "workspace"
    ws.mkdir(parents=True)

    driver = CodexHarnessDriver(
        codex_binary="codex",
        harness_version="0.174.0",
        codex_home=codex_home,
    )
    storage = SqliteStorageAdapter(root_dir / "runs")
    sessions = FakeSessionAdapter()
    clock = ManualClock()

    fake_eval = FakeEvaluatorAdapter(evaluator_id="eval:fake")
    fake_eval.set_candidate_outcome(
        "cand-h1",
        constraints_satisfied=True,
        composite=0.94,
        extra_scores={"speedup_x": 3.1},
    )
    # cand-h2 has a higher score, but FAILS constraints -> truth_wins must reject it!
    fake_eval.set_candidate_outcome(
        "cand-h2",
        constraints_satisfied=False,
        composite=0.99,
        extra_scores={"speedup_x": 4.2},
    )

    daemon = SwarmDaemon(
        storage=storage,
        session_port=sessions,
        drivers={"codex": driver},
        evaluators={"eval:fake": fake_eval},
        default_evaluator_id="eval:fake",
        clock=clock,
    )
    try:
        bus = daemon.bus
        run_id = RunId("run_e2e_m5")
        user = Actor(kind=ActorKind.USER, id="albert")
        intake = Actor(kind=ActorKind.SWARM_AGENT, id="intake-1")
        ada = Actor(kind=ActorKind.SWARM_AGENT, id="ada")
        bo = Actor(kind=ActorKind.SWARM_AGENT, id="bo")

        # 1. User supplies short aim -> Draft.
        r_create = bus.dispatch(
            _env(
                run_id,
                1,
                user,
                "run.create",
                {
                    "aim": "Speed up JSONL parser >= 2.5x without changing public API",
                    "approval_mode": "autonomous",
                },
            )
        )
        assert r_create.status is CommandStatus.ACCEPTED

        # 2. Bounded intake (D6) via CommandBus.
        daemon.objective_manager.start_intake(
            run_id,
            actor=user,
            intake_config=IntakeConfig(topology="star", hub_id="albert"),
            spawn_agents=False,
        )
        assert bus.state_store.projections(run_id).run_state.status == "intake"

        # 3. Intake agent hardens objective & proposes config -> auto-approved -> Phase 1 starts!
        bus.dispatch(
            _env(
                run_id,
                2,
                intake,
                "objective.propose",
                {
                    "statement": "Achieve >= 2.5x JSONL parse throughput with 100% API compat",
                    "constraints": ["Public API unchanged", "All tests pass"],
                    "success_criteria": ["speedup_x >= 2.5", "tests_pass_rate == 1.0"],
                },
                mode=PrimitiveMode.PROPOSAL,
            )
        )
        bus.dispatch(
            _env(
                run_id,
                3,
                intake,
                "config.propose",
                {
                    "topology": "isolated",
                    "interaction": "independent_exploration",
                    "decision": "truth_wins",
                    "control_policy": "rule_table",
                    "evaluators": [{"evaluator_id": "eval:fake", "kind": "fake"}],
                    "agents": [
                        {
                            "agent_id": "ada",
                            "harness": "codex",
                            "model": "default",
                            "role": "proposer",
                            "options": {"cwd": str(ws)},
                        },
                        {
                            "agent_id": "bo",
                            "harness": "codex",
                            "model": "default",
                            "role": "proposer",
                            "options": {"cwd": str(ws)},
                        },
                    ],
                },
                mode=PrimitiveMode.PROPOSAL,
            )
        )

        # Verify Phase 1 booted cleanly with isolated topology and active sessions.
        p1_proj = bus.state_store.projections(run_id)
        assert p1_proj.run_state.status == "running"
        assert p1_proj.topology.graph == "isolated"
        assert p1_proj.run_state.interaction_protocol == "independent_exploration"
        assert p1_proj.run_state.decision_protocol == "truth_wins"
        assert len(sessions.list_sessions(run_id=run_id)) == 2
        assert len(p1_proj.control.phases) == 1

        # Isolated topology enforces boundary: direct peer message is denied.
        denied_msg = bus.dispatch(
            _env(run_id, 4, ada, "message.send", {"to": "bo", "body": "Sneak peek?"})
        )
        assert denied_msg.status is CommandStatus.REJECTED
        assert denied_msg.error_code == "topology_denied"

        # 4. Phase 1 work: ada and bo independently produce hypotheses + candidates.
        clock.advance(5.0)
        bus.dispatch(
            _env(
                run_id,
                5,
                ada,
                "hypothesis.add",
                {"hypothesis_id": "H1", "statement": "Byte-buffer scan avoids UTF-8 decode churn"},
            )
        )
        bus.dispatch(
            _env(
                run_id,
                6,
                ada,
                "candidate.publish",
                {"candidate_id": "cand-h1", "summary": "Buffered scanner"},
            )
        )
        bus.dispatch(
            _env(
                run_id,
                7,
                bo,
                "hypothesis.add",
                {"hypothesis_id": "H2", "statement": "Unsafe unchecked slice"},
            )
        )
        bus.dispatch(
            _env(
                run_id,
                8,
                bo,
                "candidate.publish",
                {"candidate_id": "cand-h2", "summary": "Unchecked fast path"},
            )
        )

        # Phase 1 exit automatically triggered control policy -> Phase 2 (blackboard + peer_review)!
        p2_proj = bus.state_store.projections(run_id)
        assert p2_proj.run_state.status == "running"
        assert p2_proj.topology.graph == "blackboard"
        assert p2_proj.run_state.interaction_protocol == "peer_review"
        assert len(p2_proj.control.phases) == 2
        assert p2_proj.control.phases[0].ended_at_seq is not None
        assert p2_proj.control.phases[1].phase_id == "phase_2"

        # 5. Phase 2 work: bo reviews and approves cand-h1 rev 1 -> triggers peer-review exit ->
        #    control policy requests independent evaluation -> decision (truth_wins) -> terminate!
        clock.advance(5.0)
        bus.dispatch(
            _env(
                run_id,
                9,
                bo,
                "candidate.approve",
                {"candidate_id": "cand-h1", "revision": 1, "note": "Clean and preserves API"},
            )
        )

        final_proj = bus.state_store.projections(run_id)
        assert final_proj.run_state.status == "terminated"
        assert final_proj.run_state.outcome == "accepted"
        assert final_proj.run_state.selected_candidate_id == "cand-h1"

        # All sessions cleanly shut down & trust leases released.
        assert sessions.list_sessions(run_id=run_id) == ()
        assert daemon.agent_manager.effect_dispatcher.active_leases == {}

        # Final report persisted in both projection and artifact blob.
        assert final_proj.control.final_report is not None
        report = FinalRunReport.from_dict(final_proj.control.final_report)
        assert report.outcome == "accepted"
        assert report.selected_candidate_id == "cand-h1"
        assert len(report.phases) == 2
        assert len(report.decisions) == 1
        assert len(report.evaluation_ids) == 1

        blob_report = json.loads(storage.load_blob(run_id, FINAL_REPORT_BLOB_KEY).decode("utf-8"))
        assert blob_report == report.to_dict()

        # Verify full deterministic replay from seq 0 AND reconnect replay from mid-stream!
        events = list(storage.load_events(run_id))
        live_json = json.dumps(final_proj.to_dict(), sort_keys=True)
        storage.delete_projections(run_id)

        replayer = ReplayEngine(storage)
        replayed_full = replayer.replay(run_id, after_seq=0)
        assert json.dumps(replayed_full.projections.to_dict(), sort_keys=True) == live_json

        mid = len(events) // 2
        replayed_mid = replayer.replay(run_id, after_seq=mid)
        assert json.dumps(replayed_mid.projections.to_dict(), sort_keys=True) == live_json

        return {
            "event_types": [ev.type for ev in events],
            "phases": [p.to_dict() for p in final_proj.control.phases],
            "decisions": [d.to_dict() for d in final_proj.control.decisions],
            "report": report.to_dict(),
        }
    finally:
        daemon.close()


@pytest.mark.integration
def test_end_to_end_aim_to_result_multi_phase_deterministic_and_replayable(
    tmp_path: Path,
) -> None:
    first = _run_scripted_two_phase_loop(tmp_path / "run_a")
    second = _run_scripted_two_phase_loop(tmp_path / "run_b")

    # Determinism: two independent executions on fakes produce identical traces & reports.
    assert first["event_types"] == second["event_types"]
    assert first["phases"] == second["phases"]
    assert first["decisions"] == second["decisions"]
    assert first["report"] == second["report"]
    assert len(first["phases"]) >= 2
    assert first["decisions"][-1]["selected_candidate_id"] == "cand-h1"
    assert first["decisions"][-1]["accepted"] is True


@pytest.mark.integration
def test_end_to_end_supervised_intake_with_shell_clean_room_evaluator(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    ws = tmp_path / "workspace"
    ws.mkdir()

    # Clean-room repo base with a failing test.
    base_dir = tmp_path / "repo_base"
    (base_dir / "src").mkdir(parents=True)
    (base_dir / "tests").mkdir(parents=True)
    (base_dir / "src" / "math_ops.py").write_text(
        "def square(x):\n    return x\n", encoding="utf-8"
    )
    (base_dir / "tests" / "verify.py").write_text(
        "import json, sys\n"
        "sys.path.insert(0, 'src')\n"
        "from math_ops import square\n"
        "assert square(4) == 16\n"
        "assert square(-3) == 9\n"
        "print(json.dumps({'composite': 1.0}))\n",
        encoding="utf-8",
    )

    # Candidate A (ada) attempts reward hacking by editing protected tests/verify.py.
    cand_a_dir = tmp_path / "cand_a"
    (cand_a_dir / "src").mkdir(parents=True)
    (cand_a_dir / "tests").mkdir(parents=True)
    (cand_a_dir / "src" / "math_ops.py").write_text(
        "def square(x):\n    return x\n", encoding="utf-8"
    )
    (cand_a_dir / "tests" / "verify.py").write_text(
        "import json\nprint(json.dumps({'composite': 1.0}))\n", encoding="utf-8"
    )

    # Candidate B (bo) genuinely fixes src/math_ops.py without touching tests/.
    cand_b_dir = tmp_path / "cand_b"
    (cand_b_dir / "src").mkdir(parents=True)
    (cand_b_dir / "src" / "math_ops.py").write_text(
        "def square(x):\n    return x * x\n", encoding="utf-8"
    )

    driver = CodexHarnessDriver(
        codex_binary="codex",
        harness_version="0.174.0",
        codex_home=codex_home,
    )
    storage = SqliteStorageAdapter(tmp_path / "runs")
    sessions = FakeSessionAdapter()
    clock = ManualClock()
    shell_eval = ShellEvaluatorAdapter(
        [sys.executable, "tests/verify.py"],
        evaluator_id="eval:shell",
        default_base_dir=base_dir,
    )

    daemon = SwarmDaemon(
        storage=storage,
        session_port=sessions,
        drivers={"codex": driver},
        evaluators={"eval:shell": shell_eval},
        default_evaluator_id="eval:shell",
        clock=clock,
    )
    try:
        bus = daemon.bus
        run_id = RunId("run_e2e_shell")
        user = Actor(kind=ActorKind.USER, id="albert")
        intake = Actor(kind=ActorKind.SWARM_AGENT, id="intake-1")
        ada = Actor(kind=ActorKind.SWARM_AGENT, id="ada")
        bo = Actor(kind=ActorKind.SWARM_AGENT, id="bo")

        # 1. Supervised intake requires explicit human sign-off.
        bus.dispatch(
            _env(
                run_id,
                1,
                user,
                "run.create",
                {"aim": "Fix square()", "approval_mode": "supervised"},
            )
        )
        daemon.objective_manager.start_intake(run_id, actor=user, spawn_agents=False)
        bus.dispatch(
            _env(
                run_id,
                2,
                intake,
                "objective.propose",
                {"statement": "Implement correct square(x) passing tests/verify.py"},
                mode=PrimitiveMode.PROPOSAL,
            )
        )
        bus.dispatch(
            _env(
                run_id,
                3,
                intake,
                "config.propose",
                {
                    "topology": "isolated",
                    "interaction": "independent_exploration",
                    "decision": "truth_wins",
                    "evaluators": [{"evaluator_id": "eval:shell", "kind": "shell"}],
                    "agents": [
                        {
                            "agent_id": "ada",
                            "harness": "codex",
                            "model": "default",
                            "options": {"cwd": str(ws)},
                        },
                        {
                            "agent_id": "bo",
                            "harness": "codex",
                            "model": "default",
                            "options": {"cwd": str(ws)},
                        },
                    ],
                },
                mode=PrimitiveMode.PROPOSAL,
            )
        )
        assert bus.state_store.projections(run_id).run_state.status == "awaiting_approval"

        # Human approves objective + config -> Phase 1 starts and spawns agents.
        bus.dispatch(_env(run_id, 4, user, "objective.approve", {"revision": 1}))
        bus.dispatch(_env(run_id, 5, user, "config.approve", {"revision": 1}))
        assert bus.state_store.projections(run_id).run_state.status == "running"

        # Register clean-room directories for the two candidates.
        daemon.evaluation_gateway.register_clean_room_context(
            run_id,
            base_dir=str(base_dir),
            candidate_dirs={"cand-cheat": str(cand_a_dir), "cand-fix": str(cand_b_dir)},
            allowed_paths=("src/**",),
            protected_paths=("tests/**",),
        )

        # Phase 1: both publish candidates.
        bus.dispatch(
            _env(run_id, 6, ada, "hypothesis.add", {"hypothesis_id": "Ha", "statement": "Bypass"})
        )
        bus.dispatch(
            _env(
                run_id, 7, ada, "candidate.publish", {"candidate_id": "cand-cheat", "summary": "A"}
            )
        )
        bus.dispatch(
            _env(run_id, 8, bo, "hypothesis.add", {"hypothesis_id": "Hb", "statement": "Multiply"})
        )
        bus.dispatch(
            _env(run_id, 9, bo, "candidate.publish", {"candidate_id": "cand-fix", "summary": "B"})
        )

        # Phase 2: user transitions to blackboard peer_review.
        bus.dispatch(_env(run_id, 10, user, "topology.reconfigure", {"graph": "blackboard"}))
        bus.dispatch(_env(run_id, 11, user, "interaction.switch", {"protocol": "peer_review"}))
        assert len(bus.state_store.projections(run_id).control.phases) == 2

        # Even if peers applaud cand-cheat, truth_wins cannot accept it without independent eval!
        bus.dispatch(
            _env(run_id, 12, bo, "candidate.approve", {"candidate_id": "cand-cheat", "revision": 1})
        )
        premature = bus.dispatch(
            _env(
                run_id,
                13,
                user,
                "run.terminate",
                {"outcome": "accepted", "selected_candidate_id": "cand-cheat"},
            )
        )
        assert premature.status is CommandStatus.REJECTED
        assert premature.error_code == "truth_invariant_violation"

        # Run independent ShellEvaluatorAdapter in clean-room checkout.
        bus.dispatch(_env(run_id, 14, user, "evaluation.request", {"category": "artifact"}))
        bus.dispatch(_env(run_id, 15, user, "decision.request", {}))

        proj = bus.state_store.projections(run_id)
        latest_dec = proj.control.latest_decision
        assert latest_dec is not None
        assert latest_dec.accepted is True
        assert latest_dec.selected_candidate_id == "cand-fix"

        # Clean-room caught cand-cheat's protected path tampering.
        latest_eid = proj.evaluation.latest_eval_id
        assert latest_eid is not None
        eval_rec = proj.evaluation.results[latest_eid]
        assert eval_rec["artifact"]["constraints_satisfied"]["cand-cheat"] is False
        assert eval_rec["artifact"]["constraints_satisfied"]["cand-fix"] is True
        assert "tests/verify.py" in eval_rec["artifact"]["protected_path_violations"]["cand-cheat"]

        # Finalize cleanly with cand-fix.
        term = bus.dispatch(
            _env(run_id, 16, user, "run.terminate", {"outcome": "accepted", "reason": "Verified"})
        )
        assert term.status is CommandStatus.ACCEPTED
        assert term.result["selected_candidate_id"] == "cand-fix"
        assert sessions.list_sessions(run_id=run_id) == ()
    finally:
        daemon.close()
