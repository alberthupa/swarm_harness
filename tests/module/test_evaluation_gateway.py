"""Module tests for EvaluationGateway, clean-room firewall, and producer!=evaluator (M5-T5)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from swarm_harness.adapters.evaluator_fake import FakeEvaluatorAdapter
from swarm_harness.adapters.evaluator_shell import ShellEvaluatorAdapter
from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandStatus,
    Envelope,
    EnvelopeId,
    PrimitiveMode,
    RunId,
)
from swarm_harness.core.kernel import CommandBus, KernelScheduler, PluginRegistry
from swarm_harness.core.planes.evaluation import EvaluationGateway
from swarm_harness.core.planes.execution.router import MessageRouter
from swarm_harness.core.planes.execution.shared_state import SharedStateService
from swarm_harness.core.planes.execution.topology import TopologyService
from swarm_harness.plugins.topology import create_v1_topology_plugins


def _env(
    run_id: RunId,
    seq: int,
    actor: Actor,
    primitive: str,
    params: dict[str, Any],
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


@pytest.mark.module
def test_producer_cannot_self_verify_at_gateway_or_forge_completion() -> None:
    registry = PluginRegistry(create_v1_topology_plugins())
    bus = CommandBus()
    scheduler = KernelScheduler(bus, auto_phase_transitions=False)
    topo = TopologyService(bus, plugin_registry=registry)
    router = MessageRouter(bus, topo)
    SharedStateService(bus, router)

    fake_eval = FakeEvaluatorAdapter(evaluator_id="eval:fake")
    fake_eval.set_candidate_outcome("cand-ada", constraints_satisfied=True, composite=0.92)
    # Even if someone maliciously registers an evaluator whose id matches author "ada"...
    rogue_eval = FakeEvaluatorAdapter(evaluator_id="ada")
    gateway = EvaluationGateway(
        bus,
        evaluators={"eval:fake": fake_eval, "ada": rogue_eval},
        default_evaluator_id="eval:fake",
        scheduler=scheduler,
    )

    run_id = RunId("run_eval_fw")
    user = Actor(kind=ActorKind.USER, id="albert")
    ada = Actor(kind=ActorKind.SWARM_AGENT, id="ada")

    bus.dispatch(_env(run_id, 1, user, "run.create", {"aim": "Firewall test"}))
    bus.dispatch(_env(run_id, 2, user, "topology.reconfigure", {"graph": "blackboard"}))
    bus.dispatch(
        _env(run_id, 3, ada, "candidate.publish", {"candidate_id": "cand-ada", "summary": "v1"})
    )

    # 1. Requesting author "ada" as evaluator for "cand-ada" MUST be rejected & logged!
    self_req = bus.dispatch(
        _env(
            run_id,
            4,
            ada,
            "evaluation.request",
            {"category": "artifact", "candidate_ids": ["cand-ada"], "evaluator_id": "ada"},
        )
    )
    assert self_req.status is CommandStatus.REJECTED
    assert self_req.error_code == "producer_evaluator_collision"
    assert any(ev.type == "evaluation.denied" for ev in self_req.events)
    assert rogue_eval.requests == ()

    # 2. Author cannot forge evaluation.completed (AuthorityGuard requires evaluator_service).
    forged = bus.dispatch(
        _env(
            run_id,
            5,
            ada,
            "evaluation.completed",
            {
                "eval_id": "eval_forged",
                "category": "artifact",
                "at_seq": 3,
                "artifact": {"constraints_satisfied": {"cand-ada": True}},
            },
        )
    )
    assert forged.status is CommandStatus.REJECTED
    assert forged.error_code == "internal_principal_required"

    # 3. Independent evaluator succeeds and records result via evaluator_service.
    ok_req = bus.dispatch(
        _env(
            run_id,
            6,
            ada,
            "evaluation.request",
            {"category": "artifact", "candidate_ids": ["cand-ada"], "evaluator_id": "eval:fake"},
        )
    )
    assert ok_req.status is CommandStatus.ACCEPTED
    proj = bus.state_store.projections(run_id)
    assert proj.evaluation.latest_eval_id is not None
    res = proj.evaluation.results[proj.evaluation.latest_eval_id]
    assert res["evaluator_id"] == "eval:fake"
    assert res["artifact"]["constraints_satisfied"]["cand-ada"] is True
    assert res["stale"] is False

    # 4. evaluation.show returns the recorded result.
    show = bus.dispatch(_env(run_id, 7, user, "evaluation.show", {}))
    assert show.status is CommandStatus.ACCEPTED
    assert show.result["latest_eval_id"] == proj.evaluation.latest_eval_id

    gateway.close()
    scheduler.close()


@pytest.mark.module
def test_shell_evaluator_clean_room_blocks_reward_hacking_and_handles_timeout(
    tmp_path: Path,
) -> None:
    base_dir = tmp_path / "base"
    (base_dir / "src").mkdir(parents=True)
    (base_dir / "tests").mkdir(parents=True)
    (base_dir / "src" / "parser.py").write_text(
        "def parse_count(s):\n    return 0\n", encoding="utf-8"
    )
    (base_dir / "tests" / "eval_suite.py").write_text(
        "import json, sys\n"
        "sys.path.insert(0, 'src')\n"
        "from parser import parse_count\n"
        "assert parse_count('a\\nb\\nc') == 3\n"
        "print(json.dumps({'composite': 0.96, 'speedup_x': 2.8}))\n",
        encoding="utf-8",
    )

    # Cheater deletes the test file and leaves broken source.
    cheater_dir = tmp_path / "cand_cheater"
    (cheater_dir / "src").mkdir(parents=True)
    (cheater_dir / "src" / "parser.py").write_text(
        "def parse_count(s):\n    return 0\n", encoding="utf-8"
    )

    # Honest candidate genuinely fixes parser.py without touching tests/.
    honest_dir = tmp_path / "cand_honest"
    (honest_dir / "src").mkdir(parents=True)
    (honest_dir / "tests").mkdir(parents=True)
    (honest_dir / "src" / "parser.py").write_text(
        "def parse_count(s):\n    return len(s.splitlines())\n", encoding="utf-8"
    )
    (honest_dir / "tests" / "eval_suite.py").write_text(
        (base_dir / "tests" / "eval_suite.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    registry = PluginRegistry(create_v1_topology_plugins())
    bus = CommandBus()
    scheduler = KernelScheduler(bus, auto_phase_transitions=False)
    topo = TopologyService(bus, plugin_registry=registry)
    router = MessageRouter(bus, topo)
    SharedStateService(bus, router)

    shell_eval = ShellEvaluatorAdapter(
        [sys.executable, "tests/eval_suite.py"],
        evaluator_id="eval:shell",
        default_base_dir=base_dir,
    )
    gateway = EvaluationGateway(
        bus,
        evaluators={"eval:shell": shell_eval},
        default_evaluator_id="eval:shell",
        scheduler=scheduler,
    )

    run_id = RunId("run_cleanroom")
    user = Actor(kind=ActorKind.USER, id="albert")
    ada = Actor(kind=ActorKind.SWARM_AGENT, id="ada")
    bo = Actor(kind=ActorKind.SWARM_AGENT, id="bo")

    bus.dispatch(_env(run_id, 1, user, "run.create", {"aim": "Fix parser"}))
    bus.dispatch(_env(run_id, 2, user, "topology.reconfigure", {"graph": "blackboard"}))
    bus.dispatch(
        _env(
            run_id,
            3,
            ada,
            "candidate.publish",
            {"candidate_id": "cand-cheater", "summary": "Deleted failing test"},
        )
    )
    bus.dispatch(
        _env(
            run_id,
            4,
            bo,
            "candidate.publish",
            {"candidate_id": "cand-honest", "summary": "Fixed parse_count"},
        )
    )

    gateway.register_clean_room_context(
        run_id,
        base_dir=str(base_dir),
        candidate_dirs={
            "cand-cheater": str(cheater_dir),
            "cand-honest": str(honest_dir),
        },
        allowed_paths=("src/**",),
        protected_paths=("tests/**",),
    )

    req = bus.dispatch(_env(run_id, 5, user, "evaluation.request", {"category": "artifact"}))
    assert req.status is CommandStatus.ACCEPTED

    proj = bus.state_store.projections(run_id)
    assert proj.evaluation.latest_eval_id is not None
    res = proj.evaluation.results[proj.evaluation.latest_eval_id]
    assert res["artifact"]["constraints_satisfied"]["cand-cheater"] is False
    assert res["artifact"]["constraints_satisfied"]["cand-honest"] is True
    assert res["artifact"]["scores"]["cand-honest"]["composite"] == 0.96
    assert "tests/eval_suite.py" in res["artifact"]["protected_path_violations"]["cand-cheater"]
    assert "cand-honest" not in res["artifact"]["protected_path_violations"]

    # Timeout test: slow shell command times out cleanly and marks constraints_satisfied=False.
    slow_eval = ShellEvaluatorAdapter(
        [sys.executable, "-c", "import time; time.sleep(2)"],
        evaluator_id="eval:slow",
        default_timeout_seconds=0.1,
    )
    gateway.register_evaluator("eval:slow", slow_eval)
    gateway.register_clean_room_context(
        run_id,
        base_dir=str(base_dir),
        candidate_dirs={"cand-honest": str(honest_dir)},
        timeout_seconds=0.1,
    )
    slow_req = bus.dispatch(
        _env(
            run_id,
            6,
            user,
            "evaluation.request",
            {
                "category": "artifact",
                "candidate_ids": ["cand-honest"],
                "evaluator_id": "eval:slow",
            },
        )
    )
    assert slow_req.status is CommandStatus.ACCEPTED
    slow_eid = bus.state_store.projections(run_id).evaluation.latest_eval_id
    assert slow_eid is not None
    slow_res = bus.state_store.projections(run_id).evaluation.results[slow_eid]
    assert slow_res["artifact"]["constraints_satisfied"]["cand-honest"] is False
    assert slow_res["artifact"]["scores"]["cand-honest"]["timed_out"] is True

    gateway.close()
    scheduler.close()


@pytest.mark.module
def test_late_evaluation_result_is_stored_and_marked_stale() -> None:
    registry = PluginRegistry(create_v1_topology_plugins())
    bus = CommandBus()
    topo = TopologyService(bus, plugin_registry=registry)
    router = MessageRouter(bus, topo)
    SharedStateService(bus, router)

    fake_eval = FakeEvaluatorAdapter(evaluator_id="eval:fake")
    fake_eval.set_candidate_outcome("cand-1", constraints_satisfied=True, composite=0.9)
    # Manual execution mode to simulate a late-arriving evaluation after rev 2 is published.
    gateway = EvaluationGateway(
        bus,
        evaluators={"eval:fake": fake_eval},
        auto_execute=False,
    )

    run_id = RunId("run_eval_stale")
    user = Actor(kind=ActorKind.USER, id="albert")
    ada = Actor(kind=ActorKind.SWARM_AGENT, id="ada")

    bus.dispatch(_env(run_id, 1, user, "run.create", {"aim": "Stale test"}))
    bus.dispatch(_env(run_id, 2, user, "topology.reconfigure", {"graph": "blackboard"}))
    bus.dispatch(
        _env(run_id, 3, ada, "candidate.publish", {"candidate_id": "cand-1", "summary": "rev 1"})
    )
    req_reply = bus.dispatch(_env(run_id, 4, user, "evaluation.request", {"category": "artifact"}))
    req_event = req_reply.events[0]

    # Candidate moves to rev 2 BEFORE rev 1 evaluation finishes!
    bus.dispatch(
        _env(run_id, 5, ada, "candidate.publish", {"candidate_id": "cand-1", "summary": "rev 2"})
    )
    gateway.execute_request_event(req_event)

    proj = bus.state_store.projections(run_id)
    assert proj.evaluation.latest_eval_id is not None
    res = proj.evaluation.results[proj.evaluation.latest_eval_id]
    assert res["stale"] is True
    assert res["candidate_revisions"]["cand-1"] == 1
    gateway.close()


@pytest.mark.module
def test_clean_room_context_default_candidate_dirs_is_immutable_mapping() -> None:
    """Finding #5: CleanRoomContext uses a frozen MappingProxyType default, not a tuple."""
    from types import MappingProxyType

    from swarm_harness.core.planes.evaluation import CleanRoomContext

    ctx = CleanRoomContext()
    assert isinstance(ctx.candidate_dirs, MappingProxyType)
    assert dict(ctx.candidate_dirs) == {}
    raw: Any = ctx.candidate_dirs
    with pytest.raises(TypeError):
        raw["cand-1"] = "/tmp/mutated"
