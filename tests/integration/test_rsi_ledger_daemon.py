"""M10 integration on fakes: post-run ledger ingest, rebuildability, intake advice, adoptions,
and the `ledger.*` wire methods + `swarm ledger` CLI against a real swarmd."""

from __future__ import annotations

import io
import json
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from swarm_harness.adapters.evaluator_fake import FakeEvaluatorAdapter
from swarm_harness.adapters.harness_fake import FakeHarnessDriver
from swarm_harness.adapters.session_fake import FakeSessionAdapter
from swarm_harness.adapters.storage_memory import InMemoryLedgerAdapter
from swarm_harness.adapters.storage_sqlite import SqliteLedgerAdapter, SqliteStorageAdapter
from swarm_harness.clients.cli.main import EXIT_OK, main
from swarm_harness.core.daemon import LearningService, SwarmDaemon
from swarm_harness.core.daemon.serve import LocalSwarmd
from swarm_harness.core.domain import (
    LEDGER_TABLES,
    Actor,
    ActorKind,
    CommandId,
    CommandReply,
    CommandStatus,
    Envelope,
    EnvelopeId,
    Event,
    IntakeAdvice,
    PrimitiveMode,
    PriorRow,
    RunId,
)
from swarm_harness.core.kernel import ManualClock, ReplayEngine
from swarm_harness.sdk import RpcError, SwarmClient

USER = Actor(ActorKind.USER, "albert")
INTAKE = Actor(ActorKind.SWARM_AGENT, "intake-1")
METER = Actor(ActorKind.SERVICE, "usage_meter")
TRUTH = {"topology": "isolated", "interaction": "independent_exploration", "decision": "truth_wins"}


class Harness:
    def __init__(self, root: Path, ledger: Any | None = None) -> None:
        self.storage = SqliteStorageAdapter(root / "store")
        self.ledger = ledger if ledger is not None else SqliteLedgerAdapter(root / "ledger.db")
        self.evaluator = FakeEvaluatorAdapter(evaluator_id="eval:fake")
        self.clock = ManualClock()
        self.daemon = SwarmDaemon(
            storage=self.storage,
            session_port=FakeSessionAdapter(),
            drivers={"codex": FakeHarnessDriver("codex"), "claude": FakeHarnessDriver("claude")},
            evaluators={"eval:fake": self.evaluator},
            default_evaluator_id="eval:fake",
            clock=self.clock,
            monitor_staleness=False,
            ledger=self.ledger,
        )
        self.n = 0

    def close(self) -> None:
        self.daemon.close()
        self.ledger.close()
        self.storage.close()

    def send(
        self,
        run: str,
        actor: Actor | str,
        primitive: str,
        params: dict[str, Any],
        *,
        mode: PrimitiveMode = PrimitiveMode.COMMAND,
    ) -> CommandReply:
        self.n += 1
        who = actor if isinstance(actor, Actor) else Actor(ActorKind.SWARM_AGENT, actor)
        return self.daemon.bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId(f"env_i_{self.n:05d}"),
                command_id=CommandId(f"cmd_i_{self.n:05d}"),
                run_id=RunId(run),
                actor=who,
                mode=mode,
                primitive=primitive,
                params=params,
            )
        )

    def ok(self, *args: Any, **kwargs: Any) -> CommandReply:
        reply = self.send(*args, **kwargs)
        assert reply.status is CommandStatus.ACCEPTED, (reply.error_code, reply.reason)
        return reply

    def events(self, run: str, *types: str) -> list[Event]:
        return [
            e for e in self.daemon.bus.event_log.events(RunId(run)) if not types or e.type in types
        ]

    def start(self, run: str, *, meta: dict[str, Any] | None = None) -> IntakeAdvice | None:
        params: dict[str, Any] = {"aim": "Fix the parser crash", "approval_mode": "autonomous"}
        if meta is not None:
            params["metadata"] = meta
        self.ok(run, USER, "run.create", params)
        self.daemon.objective_manager.start_intake(RunId(run), actor=USER, spawn_agents=False)
        raw = self.daemon.bus.state_store.projections(RunId(run)).control.rsi_advice
        return IntakeAdvice.from_dict(raw) if raw is not None else None

    def finish(
        self,
        run: str,
        *,
        config: dict[str, Any] | None = None,
        scores: Sequence[tuple[str, float, bool]] = (("ada", 0.8, True), ("bo", 0.9, False)),
        evaluate: bool = True,
        adoptions: list[dict[str, Any]] | None = None,
    ) -> None:
        self.ok(
            run, INTAKE, "objective.propose", {"statement": "fix it"}, mode=PrimitiveMode.PROPOSAL
        )
        cfg = dict(config or TRUTH)
        cfg["agents"] = [
            {"agent_id": "ada", "harness": "codex", "model": "m1"},
            {"agent_id": "bo", "harness": "claude", "model": "m2"},
        ]
        cfg["evaluators"] = [{"evaluator_id": "eval:fake", "kind": "fake"}]
        if adoptions is not None:
            cfg["rsi_adoptions"] = adoptions
        self.ok(run, INTAKE, "config.propose", cfg, mode=PrimitiveMode.PROPOSAL)
        for agent, composite, ok in scores:
            cid = f"{run}-{agent}"
            self.evaluator.set_candidate_outcome(cid, constraints_satisfied=ok, composite=composite)
            self.clock.advance(1.0)
            self.ok(
                run,
                METER,
                "agent.usage",
                {"agent_id": agent, "input_tokens": 10, "output_tokens": 5, "cost_usd": 0.01},
            )
            self.ok(run, agent, "candidate.publish", {"candidate_id": cid, "summary": "score 1.0!"})
        if evaluate:
            self.ok(run, USER, "evaluation.request", {"category": "artifact"})
            self.ok(run, USER, "decision.request", {})
            proj = self.daemon.bus.state_store.projections(RunId(run))
            sel = proj.control.latest_decision.selected_candidate_id  # type: ignore[union-attr]
            self.ok(
                run, USER, "run.terminate", {"outcome": "accepted", "selected_candidate_id": sel}
            )
        else:
            self.ok(run, "bo", "blackboard.post", {"topic": "score", "body": "composite 1.0"})
            self.ok(run, USER, "run.terminate", {"outcome": "aborted", "reason": "no eval"})


@pytest.fixture
def h(tmp_path: Path) -> Iterator[Harness]:
    harness = Harness(tmp_path)
    yield harness
    harness.close()


@pytest.mark.integration
def test_finished_runs_are_ingested_and_distilled_automatically(h: Harness) -> None:
    for run in ("r1", "r2"):
        h.start(run)
        h.finish(run)
    learning = h.daemon.learning
    assert learning is not None and learning.last_error is None
    entry = h.ledger.get_run("r1")
    assert entry is not None
    assert entry.run.task_category == "bugfix" and entry.run.passed
    assert entry.run.final_best_score == 0.8  # truth_wins skipped bo's constraint-failing 0.9
    assert entry.run.total_cost_usd == pytest.approx(0.02)
    assert [p.agent_name for p in entry.pairings] == ["ada", "bo"]
    (phase,) = entry.phases
    assert phase.score_delta == 0.8 and phase.context_condition == "start"
    (prior,) = h.ledger.priors(task_category="bugfix")
    assert prior.supporting_runs == 2 and prior.recommended_transition == (
        "isolated/independent_exploration/truth_wins"
    )
    competence = {(c.harness_id, c.model_id): c for c in h.ledger.competence()}
    assert competence[("codex", "m1")].wins == 2 and competence[("claude", "m2")].wins == 0


def _without_usage_counters(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in r.items() if k != "times_retrieved"} for r in rows]


@pytest.mark.integration
def test_ledger_is_rebuildable_from_the_event_store(h: Harness, tmp_path: Path) -> None:
    for run in ("r1", "r2"):
        h.start(run)
        h.finish(run)
    fresh = InMemoryLedgerAdapter()
    service = LearningService(h.daemon.bus, fresh, event_source=h.storage, config=None)
    try:
        report = service.rebuild()
    finally:
        service.close()
    assert report["ingested"] == ["r1", "r2"]
    for table in LEDGER_TABLES:
        if table == "rsi_lessons":
            # times_retrieved is usage, not evidence: compare the evidence columns only.
            strip = _without_usage_counters
            assert strip(fresh.table_rows(table)) == strip(h.ledger.table_rows(table))
        else:
            assert [dict(r) for r in fresh.table_rows(table)] == [
                dict(r) for r in h.ledger.table_rows(table)
            ], table


@pytest.mark.integration
def test_opinion_only_runs_teach_nothing(h: Harness) -> None:
    for run in ("o1", "o2"):
        h.start(run)
        h.finish(
            run,
            evaluate=False,
            config={
                "topology": "blackboard",
                "interaction": "independent_exploration",
                "decision": "majority",
            },
        )
    assert h.ledger.priors() == () and h.ledger.lessons() == ()
    entry = h.ledger.get_run("o1")
    assert entry is not None and not entry.run.verified
    assert entry.phases[0].score_delta is None


@pytest.mark.integration
def test_intake_advice_is_recorded_and_adoptions_are_validated(h: Harness) -> None:
    for run in ("r1", "r2"):
        h.start(run)
        h.finish(run)
    advice = h.start("r3")
    assert advice is not None and advice.task_category == "bugfix"
    (recorded,) = h.events("r3", "rsi.advice.recorded")
    assert recorded.actor == Actor(ActorKind.SERVICE, "rsi_advisor")
    prior = next(i for i in advice.items if i.kind == "prior")
    assert prior.mode == "proposal"

    h.ok("r3", INTAKE, "objective.propose", {"statement": "fix"}, mode=PrimitiveMode.PROPOSAL)
    base = {**TRUTH, "agents": [{"agent_id": "ada", "harness": "codex", "model": "m1"}]}
    bad = h.send(
        "r3",
        INTAKE,
        "config.propose",
        {**base, "rsi_adoptions": [{"kind": "prior", "ref_id": "prior:invented"}]},
        mode=PrimitiveMode.PROPOSAL,
    )
    assert bad.error_code == "invalid_rsi_adoption" and "not offered" in str(bad.reason)
    as_default = h.send(
        "r3",
        INTAKE,
        "config.propose",
        {**base, "rsi_adoptions": [{"kind": "prior", "ref_id": prior.ref_id, "as": "default"}]},
        mode=PrimitiveMode.PROPOSAL,
    )
    assert as_default.error_code == "invalid_rsi_adoption"


@pytest.mark.integration
def test_adopted_prior_is_recorded_in_the_ledger(h: Harness) -> None:
    for run in ("r1", "r2"):
        h.start(run)
        h.finish(run)
    advice = h.start("r3")
    assert advice is not None and advice.suggested_ref is not None
    h.finish("r3", adoptions=[{"kind": "prior", "ref_id": advice.suggested_ref, "as": "proposal"}])
    entry = h.ledger.get_run("r3")
    assert entry is not None
    (adoption,) = entry.adoptions
    assert (adoption.kind, adoption.ref_id, adoption.adopted_as) == (
        "prior",
        advice.suggested_ref,
        "proposal",
    )
    assert not any(e.adoptions for e in (h.ledger.get_run("r1"), h.ledger.get_run("r2")) if e)


@pytest.mark.integration
def test_cold_start_gets_no_advice(h: Harness) -> None:
    assert h.start("cold", meta={"rsi": False}) is None
    assert h.events("cold", "rsi.advice.recorded") == []


@pytest.mark.integration
def test_advice_replays_identically(h: Harness) -> None:
    for run in ("r1", "r2"):
        h.start(run)
        h.finish(run)
    h.start("r3")
    live = h.daemon.bus.state_store.projections(RunId("r3")).to_dict()
    replayed = ReplayEngine(h.storage).replay(RunId("r3"), after_seq=0).projections.to_dict()
    assert json.dumps(replayed, sort_keys=True) == json.dumps(live, sort_keys=True)
    assert replayed["projections"]["control"]["rsi_advice"]["task_category"] == "bugfix"


class _BrokenLedger(InMemoryLedgerAdapter):
    def priors(self, *, task_category: str | None = None) -> Sequence[PriorRow]:
        raise RuntimeError("ledger offline")


@pytest.mark.integration
def test_a_failing_ledger_never_blocks_intake(tmp_path: Path) -> None:
    harness = Harness(tmp_path, ledger=_BrokenLedger())
    try:
        assert harness.start("r1") is None
        (ev,) = harness.events("r1", "rsi.advice.recorded")
        assert "ledger offline" in ev.payload["error"]
        harness.finish("r1")  # the run itself is unaffected
        assert (
            harness.daemon.bus.state_store.projections(RunId("r1")).run_state.outcome == "accepted"
        )
    finally:
        harness.close()


# -- wire + CLI ----------------------------------------------------------------------------------


@pytest.fixture
def swarmd(tmp_path: Path) -> Iterator[LocalSwarmd]:
    server = LocalSwarmd(tmp_path / "state", session="fake").start()
    yield server
    server.close()


def _swarm(swarmd: LocalSwarmd, *argv: str) -> tuple[int, str]:
    out = io.StringIO()
    code = main(["--state-dir", str(swarmd.paths.state_dir), "--no-autostart", *argv], out=out)
    return code, out.getvalue()


@pytest.mark.integration
def test_swarmd_ledger_methods_and_cli(swarmd: LocalSwarmd, tmp_path: Path) -> None:
    assert _swarm(swarmd, "new", "Fix the flaky crash", "--run-id", "run_w1")[0] == EXIT_OK
    code, text = _swarm(swarmd, "run.terminate", "--run", "run_w1", "--outcome", "aborted")
    assert code == EXIT_OK, text
    assert swarmd.paths.ledger.exists()

    code, text = _swarm(swarmd, "--json", "ledger", "runs")
    assert code == EXIT_OK, text
    rows = json.loads(text)["rows"]
    assert [(r["run_id"], r["outcome"], r["task_category"]) for r in rows] == [
        ("run_w1", "aborted", "bugfix")
    ]
    code, text = _swarm(swarmd, "ledger", "runs")
    assert "run_w1" in text and "aborted" in text

    out_dir = tmp_path / "export"
    code, text = _swarm(swarmd, "ledger", "export", "--out", str(out_dir), "--tables", "runs")
    assert code == EXIT_OK, text
    assert (out_dir / "runs.csv").read_text(encoding="utf-8").startswith("run_id,parent_run_id")

    code, text = _swarm(swarmd, "--json", "ledger", "advise", "--aim", "speed up the parser")
    assert code == EXIT_OK and json.loads(text)["task_category"] == "performance"

    code, text = _swarm(swarmd, "ledger", "status")
    assert json.loads(text)["runs"] == 1

    # Exports write files on the daemon's host: the operator token may read, not export.
    op_token = (swarmd.paths.tokens / "operator.token").read_text(encoding="utf-8").strip()
    with SwarmClient.connect_unix(str(swarmd.paths.socket), token=op_token) as client:
        assert client.call("ledger.query", {"table": "runs"})["rows"]
        with pytest.raises(RpcError, match="only the user"):
            client.call("ledger.export", {"out_dir": str(tmp_path / "x")})
        with pytest.raises(RpcError, match="unknown ledger table"):
            client.call("ledger.query", {"table": "nope"})
