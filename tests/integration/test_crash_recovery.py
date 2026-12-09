"""M6-T5 integration: kill the daemon mid-run, restart it on the same storage, recover the run.

DoD (project.md): a kill-and-restart-daemon test recovers a run; in-memory kernel timers
(including the interaction clock) are re-armed from the event log (arch §8.5, §11.4, ADR 0013).

The "kill" abandons daemon A without `close()` at points where real crashes leave work half done:
a post-commit dispatch that raises after its side effect, a scheduled backoff retry, and (in the
other tests) committed requests whose consumer never ran. Daemon B gets a fresh SQLite adapter on
the same directory and the same session substrate (sessions outlive the daemon, like `hc`).
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from swarm_harness.adapters.evaluator_document import DocumentRulesEvaluator, InMemoryDocuments
from swarm_harness.adapters.harness_fake import FakeHarnessDriver
from swarm_harness.adapters.health_fake import FakeHealthChecker
from swarm_harness.adapters.session_fake import FakeSessionAdapter
from swarm_harness.adapters.storage_sqlite import SqliteStorageAdapter
from swarm_harness.core.daemon import SwarmDaemon
from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandReply,
    CommandStatus,
    Envelope,
    EnvelopeId,
    Event,
    LimitKind,
    PrimitiveMode,
    RunId,
    SendReceipt,
    SessionEvent,
    SessionEventKind,
    SessionState,
    SessionStatus,
    StalenessThresholds,
)
from swarm_harness.core.kernel import ManualClock, ReplayEngine
from swarm_harness.presets import load_preset

DOC = "project-brief"
PEERS = ("ada", "bo", "di", "ev")
HARNESSES = ("claude", "codex", "agy", "opencode")
CRASH_TEXT = "please re-read the brief"
DRAFT = {"candidate_id": "project-brief", "summary": "Draft 1", "artifact_ref": "drafts/1.md"}
DOCS = InMemoryDocuments({"drafts/1.md": "# Brief\n\n## Open questions\n- scope?\n"})


class _CrashError(Exception):
    """Stands in for the daemon process dying mid-dispatch."""


class _Substrate:
    """Session substrate shared across daemons; can crash *after* performing a send."""

    def __init__(self) -> None:
        self.inner = FakeSessionAdapter()
        self.crash_after_send_text: str | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def send(self, session_id: str, text: str, **kw: Any) -> SendReceipt:
        receipt = self.inner.send(session_id, text, **kw)
        if self.crash_after_send_text is not None and text == self.crash_after_send_text:
            self.crash_after_send_text = None
            raise _CrashError(text)
        return receipt

    def list_sessions(self, **kw: Any) -> Sequence[SessionStatus]:
        return self.inner.list_sessions(**kw)


class _Client:
    def __init__(self, run_id: RunId) -> None:
        self.run_id = run_id
        self.daemon: SwarmDaemon | None = None
        self._seq = 0

    def __call__(
        self,
        actor_id: str,
        primitive: str,
        params: dict[str, Any],
        *,
        kind: ActorKind = ActorKind.SWARM_AGENT,
        mode: PrimitiveMode = PrimitiveMode.COMMAND,
    ) -> CommandReply:
        assert self.daemon is not None
        self._seq += 1
        return self.daemon.bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId(f"env_c_{self._seq:04d}"),
                command_id=CommandId(f"cmd_c_{self._seq:04d}"),
                run_id=self.run_id,
                actor=Actor(kind=kind, id=actor_id),
                mode=mode,
                primitive=primitive,
                params=params,
            )
        )


THRESHOLDS = StalenessThresholds(
    watch_interval_s=60.0,
    idle_no_progress_s=10_000.0,
    working_no_progress_s=10_000.0,
    no_liveness_s=10_000.0,
    phase_grace_s=0.0,
)


def _daemon(
    root: Path,
    substrate: _Substrate,
    clock: ManualClock,
    **kw: Any,
) -> tuple[SwarmDaemon, SqliteStorageAdapter]:
    storage = SqliteStorageAdapter(root / "runs")
    daemon = SwarmDaemon(
        storage=storage,
        session_port=substrate,  # type: ignore[arg-type]
        drivers={h: FakeHarnessDriver(h) for h in HARNESSES},
        clock=clock,
        staleness=THRESHOLDS,
        evaluators={"eval:document_rules": DocumentRulesEvaluator(DOCS)},
        **kw,
    )
    return daemon, storage


def _events(storage: SqliteStorageAdapter, run_id: RunId, event_type: str) -> list[Event]:
    return [e for e in storage.load_events(run_id) if e.type == event_type]


def _clock_targets(storage: SqliteStorageAdapter, run_id: RunId) -> list[str]:
    return sorted(
        str(e.payload["agent_id"])
        for e in _events(storage, run_id, "agent.directive.sent")
        if str(e.payload.get("text", "")).startswith("CLOCK")
    )


def _start_debate(client: _Client, root: Path) -> dict[str, Any]:
    ws = root / "ws"
    ws.mkdir(exist_ok=True)
    preset = load_preset("swarm_debate", workspace=str(ws))
    assert (
        client(
            "albert",
            "run.create",
            {"aim": preset["aim"], "approval_mode": "autonomous"},
            kind=ActorKind.USER,
        ).status
        is CommandStatus.ACCEPTED
    )
    assert client.daemon is not None
    client.daemon.objective_manager.start_intake(
        client.run_id, actor=Actor(kind=ActorKind.USER, id="albert"), spawn_agents=False
    )
    client("intake-1", "objective.propose", preset["objective"], mode=PrimitiveMode.PROPOSAL)
    reply = client("intake-1", "config.propose", preset["config"], mode=PrimitiveMode.PROPOSAL)
    assert reply.status is CommandStatus.ACCEPTED, reply.reason
    return preset


@pytest.mark.integration
def test_kill_and_restart_daemon_recovers_the_debate_run_without_repeating_side_effects(
    tmp_path: Path,
) -> None:
    run_id = RunId("run_crash_debate")
    substrate = _Substrate()
    clock = ManualClock()
    client = _Client(run_id)
    daemon_a, storage_a = _daemon(tmp_path, substrate, clock)
    client.daemon = daemon_a
    preset = _start_debate(client, tmp_path)
    interval = float(preset["config"]["interaction_config"]["clock_interval_seconds"])

    # --- Daemon A: work in progress ------------------------------------------------------
    client("ada", "candidate.publish", DRAFT)
    client("bo", "candidate.approve", {"candidate_id": DOC, "revision": 1})
    client("di", "candidate.approve", {"candidate_id": DOC, "revision": 1})
    clock.advance(interval)
    daemon_a.scheduler.tick()
    assert _clock_targets(storage_a, run_id) == sorted(PEERS)

    # ev hits a rate limit; the ladder schedules a 300s backoff retry (in-memory timer).
    ev_sid = daemon_a.agent_manager.session_id_for(run_id, "ev")
    assert ev_sid is not None
    substrate.inner.simulate_limit(ev_sid, LimitKind.RATE_LIMIT, retry_after_s=300.0)
    daemon_a.agent_manager.ingest_session_event(
        SessionEvent(
            seq=1,
            session_id=ev_sid,
            kind=SessionEventKind.LIMIT,
            run_id=run_id,
            state=SessionState.ERROR,
            limit=LimitKind.RATE_LIMIT,
            retry_after_s=300.0,
        )
    )
    assert len(_events(storage_a, run_id, "agent.restart.scheduled")) == 1
    clock.advance(100.0)
    daemon_a.scheduler.tick()

    # The daemon dies right after delivering a user message (effect left DISPATCHING).
    di_sid = daemon_a.agent_manager.session_id_for(run_id, "di")
    assert di_sid is not None
    substrate.crash_after_send_text = CRASH_TEXT
    with pytest.raises(_CrashError):
        client("albert", "agent.send", {"agent_id": "di", "text": CRASH_TEXT}, kind=ActorKind.USER)
    sessions_before = {
        s.session_id for s in substrate.inner.list_sessions(run_id=run_id, include_finished=True)
    }
    messages_before = {
        sid: list(substrate.inner.received_messages(sid)) for sid in sorted(sessions_before)
    }
    seq_before = storage_a.last_seq(run_id)
    # --- kill: daemon A is abandoned without close() -----------------------------------

    daemon_b, storage_b = _daemon(tmp_path, substrate, clock)
    client.daemon = daemon_b
    try:
        report = daemon_b.last_startup_report
        assert report is not None
        rec = report.recovered_runs[run_id]
        assert rec.epoch == 1
        assert sorted(rec.rebound_sessions) == sorted(PEERS)  # ev: rate-limited, not gone
        assert rec.lost_agents == ()
        assert rec.restored_plugins["interaction"] == "peer_review"
        assert rec.restored_plugins["decision"] == "unanimity"
        assert rec.restored_plugins["control_policy"] == "static"
        assert set(rec.rearmed_timers) >= {"interaction_clock", "health_watch", "limit_retry:ev"}
        (recovered,) = _events(storage_b, run_id, "run.recovered")
        assert recovered.payload["epoch"] == 1
        assert recovered.seq > seq_before

        # No repeated side effects: no new sessions, no re-sent message, no re-sent directive.
        assert {
            s.session_id
            for s in substrate.inner.list_sessions(run_id=run_id, include_finished=True)
        } == sessions_before
        assert {
            sid: list(substrate.inner.received_messages(sid)) for sid in sorted(sessions_before)
        } == messages_before
        assert list(substrate.inner.received_messages(di_sid)).count(CRASH_TEXT) == 1
        assert report.storage_report is not None
        assert report.storage_report.retried_completed == ()

        # The interaction clock fires again under daemon B (re-armed from the event log).
        clock.advance(interval)
        daemon_b.scheduler.tick()
        assert len(_clock_targets(storage_b, run_id)) > len(PEERS)

        # The backoff retry fires at its original deadline (300s after scheduling).
        assert _events(storage_b, run_id, "agent.restarted") == []
        clock.advance(300.0 - 100.0 - interval)
        daemon_b.scheduler.tick()
        (restarted,) = _events(storage_b, run_id, "agent.restarted")
        assert restarted.payload["agent_id"] == "ev"
        assert restarted.payload["reason"] == "limit.rate_limit: retry 1"

        # The run completes normally: the restored peer_review + unanimity + static policy.
        for peer in ("ev", "ada"):
            client(peer, "candidate.approve", {"candidate_id": DOC, "revision": 1})
        final = daemon_b.bus.state_store.projections(run_id)
        assert final.run_state.status == "terminated"
        assert final.run_state.outcome == "accepted"
        assert final.run_state.selected_candidate_id == DOC
        assert len(final.control.decisions) == 1

        live = json.dumps(final.to_dict(), sort_keys=True)
        storage_b.delete_projections(run_id)
        replayed = ReplayEngine(storage_b).replay(run_id, after_seq=0)
        assert json.dumps(replayed.projections.to_dict(), sort_keys=True) == live
    finally:
        daemon_b.close()
        storage_a.close()
        storage_b.close()


@pytest.mark.integration
def test_lost_sessions_after_restart_go_through_the_recovery_ladder(tmp_path: Path) -> None:
    run_id = RunId("run_crash_lost")
    substrate = _Substrate()
    clock = ManualClock()
    client = _Client(run_id)
    daemon_a, storage_a = _daemon(tmp_path, substrate, clock)
    client.daemon = daemon_a
    _start_debate(client, tmp_path)
    client("ada", "candidate.publish", DRAFT)
    client("bo", "candidate.approve", {"candidate_id": DOC, "revision": 1})
    # The machine rebooted: di's session is gone with the daemon.
    di_sid = daemon_a.agent_manager.session_id_for(run_id, "di")
    assert di_sid is not None
    substrate.inner.stop(di_sid, remove=True)

    daemon_b, storage_b = _daemon(tmp_path, substrate, clock)
    client.daemon = daemon_b
    try:
        report = daemon_b.last_startup_report
        assert report is not None
        assert report.recovered_runs[run_id].lost_agents == ("di",)
        health = [
            e.payload
            for e in _events(storage_b, run_id, "agent.health.changed")
            if e.payload["agent_id"] == "di"
        ]
        assert health and health[-1]["detector"] == "session_lost"
        # swarm_debate ladder: a peer that vanished before approving aborts the debate.
        proj = daemon_b.bus.state_store.projections(run_id)
        assert proj.run_state.status == "terminated"
        assert proj.run_state.outcome == "aborted"
    finally:
        daemon_b.close()
        storage_a.close()
        storage_b.close()


@pytest.mark.integration
@pytest.mark.parametrize("abandon", [True, False])
def test_a_run_with_no_surviving_session_is_abandoned_only_when_the_daemon_opts_in(
    tmp_path: Path, abandon: bool
) -> None:
    run_id = RunId("run_crash_orphan")
    substrate = _Substrate()
    clock = ManualClock()
    client = _Client(run_id)
    daemon_a, storage_a = _daemon(tmp_path, substrate, clock)
    client.daemon = daemon_a
    _start_debate(client, tmp_path)
    for peer in PEERS:  # the machine rebooted: every session is gone
        sid = daemon_a.agent_manager.session_id_for(run_id, peer)
        assert sid is not None
        substrate.inner.stop(sid, remove=True)

    daemon_b, storage_b = _daemon(tmp_path, substrate, clock, abandon_orphaned_runs=abandon)
    try:
        report = daemon_b.last_startup_report
        assert report is not None
        rec = report.recovered_runs[run_id]
        assert rec.lost_agents == PEERS
        state = daemon_b.bus.state_store.projections(run_id).run_state
        assert state.status == "terminated" and state.outcome == "aborted"
        abandoned = [
            e
            for e in _events(storage_b, run_id, "run.terminated")
            if e.actor.id == "recovery_service"
        ]
        if abandon:
            # Either the debate's own ladder aborted first or recovery did: never both.
            assert len(_events(storage_b, run_id, "run.terminated")) == 1
            assert rec.abandoned == bool(abandoned)
        else:
            assert not rec.abandoned and abandoned == []
    finally:
        daemon_b.close()
        storage_a.close()
        storage_b.close()


@pytest.mark.integration
def test_unanswered_preflight_checks_are_executed_and_the_gate_completes_once(
    tmp_path: Path,
) -> None:
    run_id = RunId("run_crash_preflight")
    substrate = _Substrate()
    clock = ManualClock()
    client = _Client(run_id)
    checkers = {h: FakeHealthChecker(h) for h in HARNESSES}
    daemon_a, storage_a = _daemon(tmp_path, substrate, clock, health_checkers=checkers)
    client.daemon = daemon_a
    # Crash between committing the gate's health.check requests and running any probe.
    daemon_a.health_monitor.close()
    _start_debate(client, tmp_path)
    assert len(_events(storage_a, run_id, "health.check.requested")) == 4
    assert _events(storage_a, run_id, "health.checked") == []
    assert _events(storage_a, run_id, "agent.spawned") == []

    checkers_b = {h: FakeHealthChecker(h) for h in HARNESSES}
    daemon_b, storage_b = _daemon(tmp_path, substrate, clock, health_checkers=checkers_b)
    client.daemon = daemon_b
    try:
        report = daemon_b.last_startup_report
        assert report is not None
        rec = report.recovered_runs[run_id]
        assert rec.restored_plugins["preflight_gate"] == "restored"
        assert sum(c.preflight_calls for c in checkers_b.values()) == 4
        assert len(_events(storage_b, run_id, "health.check.requested")) == 4, "no re-request"
        spawned = sorted(
            str(e.payload["agent_id"]) for e in _events(storage_b, run_id, "agent.spawned")
        )
        assert spawned == sorted(PEERS)
        assert len(_events(storage_b, run_id, "interaction.switched")) == 1
        assert len(substrate.inner.list_sessions(run_id=run_id)) == 4
    finally:
        daemon_b.close()
        storage_a.close()
        storage_b.close()


@pytest.mark.integration
def test_a_decision_requested_before_the_crash_is_resumed(tmp_path: Path) -> None:
    run_id = RunId("run_crash_decision")
    substrate = _Substrate()
    clock = ManualClock()
    client = _Client(run_id)
    daemon_a, storage_a = _daemon(tmp_path, substrate, clock)
    client.daemon = daemon_a
    _start_debate(client, tmp_path)
    client("ada", "candidate.publish", DRAFT)
    for peer in ("bo", "di", "ev"):
        client(peer, "candidate.approve", {"candidate_id": DOC, "revision": 1})
    # Crash between `decision.requested` commit and the decision engine running.
    daemon_a.decision_engine.close()
    client("ada", "candidate.approve", {"candidate_id": DOC, "revision": 1})
    assert len(_events(storage_a, run_id, "decision.requested")) == 1
    assert _events(storage_a, run_id, "decision.completed") == []

    daemon_b, storage_b = _daemon(tmp_path, substrate, clock)
    client.daemon = daemon_b
    try:
        final = daemon_b.bus.state_store.projections(run_id)
        assert len(_events(storage_b, run_id, "decision.completed")) == 1
        assert final.run_state.status == "terminated"
        assert final.run_state.outcome == "accepted"
    finally:
        daemon_b.close()
        storage_a.close()
        storage_b.close()


@pytest.mark.integration
def test_recovery_is_idempotent_across_repeated_restarts(tmp_path: Path) -> None:
    run_id = RunId("run_crash_twice")
    substrate = _Substrate()
    clock = ManualClock()
    client = _Client(run_id)
    daemon_a, storage_a = _daemon(tmp_path, substrate, clock)
    client.daemon = daemon_a
    _start_debate(client, tmp_path)
    storages = [storage_a]
    try:
        for expected_epoch in (1, 2):
            daemon, storage = _daemon(tmp_path, substrate, clock)
            storages.append(storage)
            client.daemon = daemon
            report = daemon.last_startup_report
            assert report is not None
            assert report.recovered_runs[run_id].epoch == expected_epoch
            # Each epoch's internal commands are distinct (no idempotent replay of old outcomes).
            reply = client(
                "ada", "candidate.publish", {"candidate_id": f"c{expected_epoch}", "summary": "s"}
            )
            assert reply.status is CommandStatus.ACCEPTED
        assert len(substrate.inner.list_sessions(run_id=run_id)) == 4
        assert daemon.bus.state_store.projections(run_id).run_state.recoveries == 2
    finally:
        for s in storages:
            s.close()


@pytest.mark.integration
def test_recovery_can_be_disabled(tmp_path: Path) -> None:
    run_id = RunId("run_crash_off")
    substrate = _Substrate()
    clock = ManualClock()
    client = _Client(run_id)
    daemon_a, storage_a = _daemon(tmp_path, substrate, clock)
    client.daemon = daemon_a
    _start_debate(client, tmp_path)
    daemon_b, storage_b = _daemon(tmp_path, substrate, clock, recover_runs=False)
    try:
        report = daemon_b.last_startup_report
        assert report is not None
        assert dict(report.recovered_runs) == {}
        assert _events(storage_b, run_id, "run.recovered") == []
    finally:
        daemon_b.close()
        storage_a.close()
        storage_b.close()
