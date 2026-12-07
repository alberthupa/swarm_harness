"""M9-T4: process diagnostics fire on fixture traces (arch §12.3), and only on them.

Each JSON file under `fixtures/diagnostics/` is a trace of primitives run through a full
daemon on fakes (`{"scores": ...}` steps script the fake evaluator). The test asserts the exact
set of `(diagnostic, kind, subject)` raised: every pathology fixture raises its finding, and
its `_healthy` twin raises nothing.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from swarm_harness.adapters.evaluator_fake import FakeEvaluatorAdapter
from swarm_harness.adapters.harness_fake import FakeHarnessDriver
from swarm_harness.adapters.session_fake import FakeSessionAdapter
from swarm_harness.adapters.storage_memory import InMemoryStorageAdapter
from swarm_harness.core.daemon import SwarmDaemon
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

FIXTURES = Path(__file__).parent / "fixtures" / "diagnostics"
TRACES = sorted(FIXTURES.glob("*.json"))
RUN = RunId("run_m9_diag")
AGENTS = ("ada", "bo", "cy")


class Trace:
    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec
        self.evaluator = FakeEvaluatorAdapter(evaluator_id="eval:fake")
        self.storage = InMemoryStorageAdapter()
        self.daemon = SwarmDaemon(
            storage=self.storage,
            session_port=FakeSessionAdapter(),
            drivers={"codex": FakeHarnessDriver("codex")},
            evaluators={"eval:fake": self.evaluator},
            default_evaluator_id="eval:fake",
            monitor_staleness=False,
            diagnostic_configs=spec.get("diagnostic_configs"),
        )
        self.n = 0

    def run(self, actor: str, primitive: str, params: dict[str, Any]) -> None:
        self.n += 1
        who = (
            Actor(ActorKind.USER, "albert")
            if actor == "user"
            else Actor(ActorKind.SWARM_AGENT, actor)
        )
        reply = self.daemon.bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId(f"env_d_{self.n:04d}"),
                command_id=CommandId(f"cmd_d_{self.n:04d}"),
                run_id=RUN,
                actor=who,
                mode=PrimitiveMode.COMMAND,
                primitive=primitive,
                params=params,
            )
        )
        assert reply.status is CommandStatus.ACCEPTED, (primitive, reply.reason)

    def play(self) -> set[tuple[str, str, str]]:
        self.run("user", "run.create", {"aim": "diagnose", "approval_mode": "autonomous"})
        roster = [{"agent_id": a, "harness": "codex", "model": "default"} for a in AGENTS]
        self.run("user", "agents.expand", {"agents": roster})
        self.run("user", "topology.reconfigure", {"graph": self.spec.get("topology", "blackboard")})
        for step in self.spec["steps"]:
            if isinstance(step, dict):
                for cid, score in step["scores"].items():
                    self.evaluator.set_candidate_outcome(
                        cid, constraints_satisfied=True, composite=score
                    )
            else:
                self.run(*step)
        return {
            (str(e.payload["diagnostic"]), str(e.payload["kind"]), str(e.payload["subject"]))
            for e in self.daemon.bus.event_log.events(RUN)
            if e.type == "diagnostic.raised"
        }


@pytest.fixture
def trace(request: pytest.FixtureRequest) -> Iterator[Trace]:
    t = Trace(json.loads(Path(request.param).read_text(encoding="utf-8")))
    try:
        yield t
    finally:
        t.daemon.close()


def test_every_diagnostic_has_a_firing_trace_and_a_healthy_twin() -> None:
    names = {p.stem for p in TRACES}
    for diagnostic in (
        "premature_convergence",
        "minority_neglect",
        "stagnation",
        "excessive_communication",
    ):
        firing = {n for n in names if n.startswith(diagnostic) and not n.endswith("_healthy")}
        assert firing, diagnostic
        assert {f"{n}_healthy" for n in firing} & names, diagnostic


@pytest.mark.parametrize("trace", TRACES, ids=[p.stem for p in TRACES], indirect=True)
def test_diagnostics_raise_exactly_the_expected_findings(trace: Trace) -> None:
    raised = trace.play()
    assert raised == {tuple(x) for x in trace.spec["expect"]}


@pytest.mark.parametrize(
    "trace", [FIXTURES / "minority_neglect.json"], ids=["minority_neglect"], indirect=True
)
def test_findings_are_recorded_out_of_band_with_a_suggested_trigger(trace: Trace) -> None:
    trace.play()
    (ev,) = [e for e in trace.daemon.bus.event_log.events(RUN) if e.type == "diagnostic.raised"]
    assert ev.actor == Actor(ActorKind.SERVICE, "diagnostic:minority_neglect")
    assert ev.payload["evidence"]["supporting_evidence"] == ["profile: 40% in gc"]
    assert ev.payload["suggested_primitive"] == {
        "primitive": "hypothesis.reopen",
        "params": {
            "hypothesis_id": "H1",
            "reason": "Dismissed despite supporting evidence and no falsification",
        },
    }
    proj = trace.daemon.bus.state_store.projections(RUN)
    assert [d["kind"] for d in proj.evaluation.diagnostics] == ["dismissed_without_falsification"]
    # Diagnostics never act: the hypothesis stays dismissed until someone reopens it.
    assert proj.shared_state.hypotheses["H1"].status == "dismissed"
    # A reopen clears the subject; a second unsupported dismissal raises again.
    trace.run("cy", "hypothesis.reopen", {"hypothesis_id": "H1", "reason": "evidence stands"})
    trace.run("bo", "hypothesis.dismiss", {"hypothesis_id": "H1", "reason": "still unlikely"})
    raised = [e for e in trace.daemon.bus.event_log.events(RUN) if e.type == "diagnostic.raised"]
    assert len(raised) == 2


def test_restart_restores_diagnostic_bookkeeping_and_never_raises_twice(tmp_path: Path) -> None:
    from swarm_harness.adapters.storage_sqlite import SqliteStorageAdapter

    storage = SqliteStorageAdapter(tmp_path / "store")
    t = Trace({"steps": []})
    t.daemon.close()

    def boot() -> SwarmDaemon:
        return SwarmDaemon(
            storage=storage,
            session_port=FakeSessionAdapter(),
            drivers={"codex": FakeHarnessDriver("codex")},
            monitor_staleness=False,
        )

    def publish() -> None:
        t.run("ada", "candidate.publish", {"candidate_id": "cand-a", "summary": "same diff"})

    def raised() -> list[str]:
        return [
            str(e.payload["kind"])
            for e in storage.load_events(RUN)
            if e.type == "diagnostic.raised"
        ]

    t.daemon = boot()
    try:
        t.play()
        for _ in range(3):  # 2 unchanged republications so far: below the limit of 3
            publish()
        assert raised() == []
        t.daemon.close()
        t.daemon = boot()  # crash + restart: counters must come back from the log
        publish()  # 3rd unchanged republication
        assert raised() == ["repeated_revisions"]
        t.daemon.close()
        t.daemon = boot()  # and the logged finding must not be raised again
        publish()
        assert raised() == ["repeated_revisions"]
    finally:
        t.daemon.close()
        storage.close()
