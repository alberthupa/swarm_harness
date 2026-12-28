"""M6-T3 integration: runtime staleness detectors + policy recovery ladder (arch §10.2.2, ADR 0011).

DoD: a fake clock drives idle/stall fixtures; recovery actions are asserted. Plus the M6-T1
follow-up: an agent exiting before approving the current revision aborts the `swarm_debate` run.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from swarmh.adapters.harness_fake import FakeHarnessDriver
from swarmh.adapters.session_fake import FakeSessionAdapter
from swarmh.core.daemon import SwarmDaemon
from swarmh.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandReply,
    CommandStatus,
    Envelope,
    EnvelopeId,
    Event,
    PrimitiveMode,
    RunId,
    SessionEvent,
    SessionEventKind,
    SessionState,
    StalenessThresholds,
)
from swarmh.core.kernel import ManualClock
from swarmh.presets import load_preset

USER = Actor(kind=ActorKind.USER, id="albert")
INTAKE = Actor(kind=ActorKind.SWARM_AGENT, id="intake-1")

THRESHOLDS = StalenessThresholds(
    watch_interval_s=10.0,
    idle_no_progress_s=60.0,
    working_no_progress_s=120.0,
    no_liveness_s=1000.0,
    token_burn_without_progress=10_000,
    repeated_output_count=3,
    phase_grace_s=20.0,
)


class _Run:
    def __init__(
        self,
        tmp_path: Path,
        *,
        thresholds: StalenessThresholds = THRESHOLDS,
        policy_config: dict[str, Any] | None = None,
        agents: tuple[str, ...] = ("ada", "bo"),
        preset: dict[str, Any] | None = None,
        run_id: str = "run_stale",
    ) -> None:
        self.ws = tmp_path / "ws"
        self.ws.mkdir(exist_ok=True)
        self.clock = ManualClock()
        self.sessions = FakeSessionAdapter()
        harnesses = ("fake", "claude", "codex", "agy", "opencode")
        self.daemon = SwarmDaemon(
            storage=None,
            session_port=self.sessions,
            drivers={h: FakeHarnessDriver(h) for h in harnesses},
            clock=self.clock,
            staleness=thresholds,
        )
        self.run = RunId(run_id)
        self._seq = 0
        self.send(
            "albert",
            "run.create",
            {"aim": "aim", "approval_mode": "autonomous"},
            kind=ActorKind.USER,
        )
        self.daemon.objective_manager.start_intake(self.run, actor=USER, spawn_agents=False)
        if preset is not None:
            objective = preset["objective"]
            config = preset["config"]
        else:
            objective = {"statement": "s"}
            config = {
                "topology": "blackboard",
                "interaction": "peer_review",
                "decision": "unanimity",
                "control_policy": "static",
                "control_policy_config": {
                    "phases": [{"decide_on_exit": True}],
                    **(policy_config or {}),
                },
                "agents": [
                    {
                        "agent_id": a,
                        "harness": "fake",
                        "model": "default",
                        "options": {"cwd": str(self.ws)},
                    }
                    for a in agents
                ],
            }
        self.send("intake-1", "objective.propose", objective, mode=PrimitiveMode.PROPOSAL)
        reply = self.send("intake-1", "config.propose", config, mode=PrimitiveMode.PROPOSAL)
        assert reply.status is CommandStatus.ACCEPTED, reply.reason
        assert self.proj().run_state.status == "running"

    def send(
        self,
        actor_id: str,
        primitive: str,
        params: dict[str, Any],
        *,
        kind: ActorKind = ActorKind.SWARM_AGENT,
        mode: PrimitiveMode = PrimitiveMode.COMMAND,
    ) -> CommandReply:
        self._seq += 1
        return self.daemon.bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId(f"env_t_{self._seq:04d}"),
                command_id=CommandId(f"cmd_t_{self._seq:04d}"),
                run_id=self.run,
                actor=Actor(kind=kind, id=actor_id),
                mode=mode,
                primitive=primitive,
                params=params,
            )
        )

    def proj(self) -> Any:
        return self.daemon.bus.state_store.projections(self.run)

    def session_state(self, agent_id: str, state: SessionState, *, reason: str = "") -> None:
        sid = self.daemon.agent_manager.session_id_for(self.run, agent_id)
        assert sid is not None
        self._seq += 1
        self.daemon.agent_manager.ingest_session_event(
            SessionEvent(
                seq=self._seq,
                session_id=sid,
                kind=SessionEventKind.STATUS,
                run_id=self.run,
                state=state,
                reason=reason or None,
            ),
            agent_id=agent_id,
        )

    def usage(self, agent_id: str, tokens: int) -> None:
        self.send(
            "usage_meter",
            "agent.usage",
            {"agent_id": agent_id, "input_tokens": tokens, "output_tokens": 0},
            kind=ActorKind.SERVICE,
        )

    def advance(self, seconds: float) -> None:
        """Advance in watch-interval steps so the periodic timer fires like real time."""
        remaining = seconds
        while remaining > 0:
            step = min(remaining, THRESHOLDS.watch_interval_s)
            self.clock.advance(step)
            self.daemon.scheduler.tick()
            remaining -= step

    def events(self, event_type: str) -> list[Event]:
        return [e for e in self.daemon.bus.event_log.events(self.run) if e.type == event_type]

    def nudges(self, agent_id: str) -> list[Event]:
        return [e for e in self.events("agent.nudged") if e.payload["agent_id"] == agent_id]

    def health(self, agent_id: str) -> list[tuple[str, str]]:
        return [
            (str(e.payload["new_state"]), str(e.payload.get("detector")))
            for e in self.events("agent.health.changed")
            if e.payload["agent_id"] == agent_id
        ]

    def close(self) -> None:
        self.daemon.close()


@pytest.fixture
def run(tmp_path: Path) -> Any:
    r = _Run(tmp_path)
    yield r
    r.close()


@pytest.mark.integration
def test_idle_stall_climbs_nudge_interrupt_restart_and_progress_resets(run: _Run) -> None:
    run.session_state("ada", SessionState.IDLE)
    run.session_state("bo", SessionState.IDLE)

    # Grace (20s) + idle threshold (60s) not reached yet: no alerts.
    run.advance(50.0)
    assert run.health("ada") == []

    # bo keeps making progress; ada does not.
    run.send("bo", "blackboard.post", {"topic": "finding", "body": "x"})
    run.advance(20.0)  # t=70: ada idle 70s without progress
    assert run.health("ada") == [("stalled", "idle_no_progress")]
    assert run.health("bo") == []
    (nudge,) = run.nudges("ada")
    assert nudge.payload == {
        "agent_id": "ada",
        "prompt": nudge.payload["prompt"],
        "interrupt": False,
    }

    run.advance(60.0)  # still stalled for another window -> next rung: interrupt
    nudges = run.nudges("ada")
    assert [n.payload["interrupt"] for n in nudges] == [False, True]

    run.advance(60.0)  # next rung: restart
    assert [e.payload["agent_id"] for e in run.events("agent.restarted")] == ["ada"]
    snap = run.proj().health.agents["ada"]
    assert snap["state"] == "stalled"
    assert snap["alerts"] == 3

    # Progress resumes -> healthy -> ladder resets: the next stall starts with a nudge again.
    run.send("ada", "candidate.publish", {"candidate_id": "doc", "summary": "d1"})
    assert run.health("ada")[-1] == ("healthy", "progress")
    assert run.proj().health.agents["ada"]["alerts"] == 0
    run.advance(70.0)
    assert run.nudges("ada")[-1].payload["interrupt"] is False
    assert len(run.nudges("ada")) == 3


@pytest.mark.integration
def test_blocked_escalates_immediately_and_recovers_on_unblock(run: _Run) -> None:
    run.session_state("bo", SessionState.BLOCKED, reason="permission prompt")
    assert run.health("bo") == [("blocked", "blocked")]
    (esc,) = run.events("run.escalated")
    assert "bo" in esc.payload["reason"]
    assert esc.payload["severity"] == "critical"
    assert run.proj().run_state.status == "paused"
    # Critical escalation pauses the run; while paused, staleness monitoring does not nudge peers.
    run.advance(300.0)
    assert run.health("bo") == [("blocked", "blocked")]
    assert run.nudges("bo") == []
    assert run.nudges("ada") == []
    # Once resumed while bo is still blocked, blocked is never nudged or re-alerted,
    # whereas the non-blocked idle peer is treated as stalled.
    reply = run.send("albert", "run.resume", {"reason": "continue"}, kind=ActorKind.USER)
    assert reply.status is CommandStatus.ACCEPTED, reply.reason
    run.advance(300.0)
    assert run.health("bo") == [("blocked", "blocked")]
    assert run.nudges("bo") == []
    assert run.nudges("ada"), "the non-blocked idle peer is still treated as stalled"
    run.session_state("bo", SessionState.WORKING)
    assert run.health("bo")[-1] == ("healthy", "blocked")


@pytest.mark.integration
def test_transient_startup_blocked_auth_is_absorbed_within_grace(run: _Run) -> None:
    # A transient `blocked:auth` flash right after spawn (e.g. agy loading cached OAuth)
    # must NOT immediately escalate or pause the run if the agent becomes idle/working.
    run.session_state("bo", SessionState.BLOCKED, reason="blocked:auth; Sign in required")
    assert run.health("bo") == []
    assert run.events("run.escalated") == []
    assert run.proj().run_state.status != "paused"

    # Session finishes booting within the startup grace window -> flash cleanly absorbed.
    run.advance(2.0)
    run.session_state("bo", SessionState.IDLE)
    run.advance(20.0)
    assert run.health("bo") == []
    assert run.events("run.escalated") == []
    assert run.proj().run_state.status != "paused"


@pytest.mark.integration
def test_persistent_blocked_auth_escalates_after_startup_grace(run: _Run) -> None:
    # If `blocked:auth` persists past blocked_auth_startup_grace_s (default 15s),
    # it escalates critical and pauses the run as a genuine sign-in failure.
    run.session_state("bo", SessionState.BLOCKED, reason="blocked:auth; Sign in required")
    assert run.health("bo") == []
    assert run.events("run.escalated") == []

    # Advance past the 15s startup grace (watch interval fires and promotes the pending block).
    run.advance(20.0)
    assert run.health("bo") == [("blocked", "blocked")]
    (esc,) = run.events("run.escalated")
    assert "bo" in esc.payload["reason"]
    assert esc.payload["severity"] == "critical"
    assert run.proj().run_state.status == "paused"


@pytest.mark.integration
def test_working_without_progress_and_token_burn_are_stalls(run: _Run) -> None:
    run.session_state("ada", SessionState.WORKING)
    run.session_state("bo", SessionState.WORKING)
    run.usage("bo", 12_000)
    run.advance(30.0)  # past grace; bo burned tokens with no progress
    assert run.health("bo") == [("stalled", "token_burn_no_progress")]
    assert run.health("ada") == []
    run.advance(100.0)  # ada working 130s without progress (threshold 120)
    assert run.health("ada")[0] == ("stalled", "working_no_progress")


@pytest.mark.integration
def test_repeated_heartbeat_marker_is_a_stall_and_new_marker_is_progress(run: _Run) -> None:
    monitor = run.daemon.staleness_monitor
    assert monitor is not None
    sid = run.daemon.agent_manager.session_id_for(run.run, "ada")
    assert sid is not None
    run.session_state("ada", SessionState.WORKING)
    run.advance(20.0)
    for _ in range(3):
        monitor.record_heartbeat(
            run.run, "ada", session_id=sid, status="working", progress_marker="m1"
        )
    run.advance(10.0)
    assert run.health("ada") == [("stalled", "repeated_output")]
    monitor.record_heartbeat(run.run, "ada", session_id=sid, status="working", progress_marker="m2")
    assert run.health("ada")[-1] == ("healthy", "progress")


@pytest.mark.integration
def test_unresponsive_ladder_skips_inapplicable_rungs_and_escalates_once(tmp_path: Path) -> None:
    r = _Run(
        tmp_path,
        agents=("ada",),
        policy_config={
            "recovery": {"ladders": {"unresponsive": ["replace", "reduce", "escalate"]}}
        },
    )
    try:
        r.session_state("ada", SessionState.LOST, reason="holder_lost")
        assert r.health("ada") == [("unresponsive", "session_lost")]
        # No replacement configured and roster at min_agents: straight to escalate.
        assert r.events("pairing.replaced") == []
        assert [e.payload["severity"] for e in r.events("run.escalated")] == ["warning"]
    finally:
        r.close()


@pytest.mark.integration
def test_replace_rung_uses_configured_replacement_pairing(tmp_path: Path) -> None:
    r = _Run(
        tmp_path,
        policy_config={
            "recovery": {
                "ladders": {"stalled": ["replace"]},
                "replacements": {"ada": {"harness": "codex", "model": "sol"}},
            }
        },
    )
    try:
        r.session_state("ada", SessionState.IDLE)
        r.session_state("bo", SessionState.IDLE)
        r.send("bo", "blackboard.post", {"topic": "t", "body": "b"})
        r.advance(70.0)
        (replaced,) = r.events("pairing.replaced")
        assert replaced.payload["agent_id"] == "ada"
        assert (replaced.payload["harness"], replaced.payload["model"]) == ("codex", "sol")
        assert r.proj().roster.agents["ada"].harness == "codex"
    finally:
        r.close()


@pytest.mark.integration
def test_protocol_specific_thresholds_give_phase_aware_grace(tmp_path: Path) -> None:
    lenient = StalenessThresholds(
        watch_interval_s=10.0,
        idle_no_progress_s=60.0,
        phase_grace_s=20.0,
        by_protocol={"peer_review": {"idle_no_progress_s": 600.0}},
    )
    r = _Run(tmp_path, thresholds=lenient)
    try:
        r.session_state("ada", SessionState.IDLE)
        r.advance(300.0)
        assert r.health("ada") == []
        r.send("albert", "interaction.switch", {"protocol": "deliberation"}, kind=ActorKind.USER)
        r.advance(10.0)
        assert r.health("ada")[0] == ("stalled", "idle_no_progress")
    finally:
        r.close()


@pytest.mark.integration
def test_commanded_kill_is_not_reported_as_unresponsive(run: _Run) -> None:
    reply = run.send("albert", "agent.kill", {"agent_id": "bo"}, kind=ActorKind.USER)
    assert reply.status is CommandStatus.ACCEPTED, reply.reason
    run.advance(200.0)
    assert run.health("bo") == []


# --- M6-T1 follow-up: prototype exit-before-approval ---------------------------------------


def _debate(tmp_path: Path) -> _Run:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    preset = load_preset("swarm_debate", workspace=str(ws))
    return _Run(tmp_path, preset=preset, run_id="run_debate_exit")


@pytest.mark.integration
def test_swarm_debate_aborts_when_a_peer_exits_before_approving(tmp_path: Path) -> None:
    r = _debate(tmp_path)
    try:
        r.send("ada", "candidate.publish", {"candidate_id": "brief", "summary": "Draft 1"})
        r.send("di", "candidate.approve", {"candidate_id": "brief", "revision": 1})
        r.session_state("bo", SessionState.EXITED, reason="exit_code=1")

        proj = r.proj()
        assert proj.run_state.status == "terminated"
        assert proj.run_state.outcome == "aborted"
        (term,) = r.events("run.terminated")
        assert "bo" in term.payload["reason"]
        assert "before approving" in term.payload["reason"]
    finally:
        r.close()


@pytest.mark.integration
def test_swarm_debate_continues_when_exiting_peer_already_approved(tmp_path: Path) -> None:
    r = _debate(tmp_path)
    try:
        r.send("ada", "candidate.publish", {"candidate_id": "brief", "summary": "Draft 1"})
        r.send("bo", "candidate.approve", {"candidate_id": "brief", "revision": 1})
        r.session_state("bo", SessionState.EXITED, reason="exit_code=0")
        assert r.proj().run_state.status == "running"
        assert r.events("run.terminated") == []
    finally:
        r.close()


@pytest.mark.integration
def test_phase_grace_suppresses_alerts_right_after_phase_start(tmp_path: Path) -> None:
    short = StalenessThresholds(
        watch_interval_s=10.0, idle_no_progress_s=5.0, phase_grace_s=35.0, no_liveness_s=1000.0
    )
    r = _Run(tmp_path, thresholds=short)
    try:
        r.session_state("ada", SessionState.IDLE)
        r.advance(30.0)
        assert r.health("ada") == []
        r.advance(10.0)
        assert r.health("ada")[0] == ("stalled", "idle_no_progress")
    finally:
        r.close()


@pytest.mark.integration
def test_phase_aware_staleness_exempts_agents_who_completed_phase_work(tmp_path: Path) -> None:
    # 1. Peer review: an agent who approved the current revision is waiting on peers, not stalled.
    #    An agent who has NOT approved still stalls normally; and if a new revision is published,
    #    the previously exempt agent must re-review or stall.
    r = _Run(tmp_path, run_id="run_phase_aware_pr")
    try:
        r.send("ada", "candidate.publish", {"candidate_id": "c1", "summary": "Draft 1"})
        r.send("ada", "candidate.approve", {"candidate_id": "c1", "revision": 1})
        r.session_state("ada", SessionState.IDLE)
        r.session_state("bo", SessionState.IDLE)

        r.advance(80.0)
        assert r.health("ada") == []
        assert r.health("bo")[0] == ("stalled", "idle_no_progress")

        # Publishing revision 2 invalidates ada's rev-1 approval; if ada stays idle, it now stalls.
        r.send(
            "bo",
            "candidate.publish",
            {"candidate_id": "c1", "summary": "Draft 2"},
        )
        r.advance(80.0)
        assert r.health("ada")[0] == ("stalled", "idle_no_progress")
    finally:
        r.close()

    # 2. Independent exploration: an agent that already published its candidate is exempt while
    #    waiting on slower peers, and once phase.exit_condition_met fires (or pending_approvals
    #    exists in supervised mode), no idle agent is flagged stalled or unresponsive.
    ws = tmp_path / "ws_ie"
    ws.mkdir(exist_ok=True)
    clock = ManualClock()
    sessions = FakeSessionAdapter()
    daemon = SwarmDaemon(
        storage=None,
        session_port=sessions,
        drivers={"fake": FakeHarnessDriver("fake")},
        clock=clock,
        staleness=StalenessThresholds(
            watch_interval_s=10.0,
            idle_no_progress_s=60.0,
            no_liveness_s=90.0,
            phase_grace_s=20.0,
        ),
    )
    run_id = RunId("run_phase_aware_ie")
    seq = 0

    def _submit(
        actor_id: str,
        primitive: str,
        params: dict[str, Any],
        *,
        kind: ActorKind = ActorKind.SWARM_AGENT,
        mode: PrimitiveMode = PrimitiveMode.COMMAND,
    ) -> CommandReply:
        nonlocal seq
        seq += 1
        return daemon.bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId(f"env_pa_{seq}"),
                command_id=CommandId(f"cmd_pa_{seq}"),
                run_id=run_id,
                actor=Actor(kind=kind, id=actor_id),
                mode=mode,
                primitive=primitive,
                params=params,
            )
        )

    try:
        assert (
            _submit(
                "albert",
                "run.create",
                {"aim": "explore", "approval_mode": "supervised"},
                kind=ActorKind.USER,
            ).status
            is CommandStatus.ACCEPTED
        )
        daemon.objective_manager.start_intake(run_id, actor=USER, spawn_agents=False)
        _submit("intake-1", "objective.propose", {"statement": "s"}, mode=PrimitiveMode.PROPOSAL)
        _submit(
            "intake-1",
            "config.propose",
            {
                "topology": "mesh",
                "interaction": "independent_exploration",
                "interaction_config": {"min_proposals": 2, "require_hypothesis": False},
                "decision": "majority",
                "control_policy": "rule_table",
                "agents": [
                    {"agent_id": "ada", "harness": "fake", "model": "default"},
                    {"agent_id": "bo", "harness": "fake", "model": "default"},
                ],
            },
            mode=PrimitiveMode.PROPOSAL,
        )
        assert (
            _submit("albert", "objective.approve", {"revision": 1}, kind=ActorKind.USER).status
            is CommandStatus.ACCEPTED
        )
        assert (
            _submit("albert", "config.approve", {"revision": 1}, kind=ActorKind.USER).status
            is CommandStatus.ACCEPTED
        )

        # ada publishes its candidate and goes idle; bo hasn't published yet.
        _submit("ada", "candidate.publish", {"candidate_id": "c-ada", "summary": "done"})
        for aid in ("ada", "bo"):
            sid = daemon.agent_manager.session_id_for(run_id, aid)
            assert sid is not None
            seq += 1
            daemon.agent_manager.ingest_session_event(
                SessionEvent(
                    seq=seq,
                    kind=SessionEventKind.STATUS,
                    session_id=sid,
                    run_id=run_id,
                    state=SessionState.IDLE,
                ),
                agent_id=aid,
            )
        for _ in range(10):
            clock.advance(10.0)
            daemon.scheduler.tick()
        ada_health = [
            e.payload["new_state"]
            for e in daemon.bus.event_log.events(run_id)
            if e.type == "agent.health.changed" and e.payload.get("agent_id") == "ada"
        ]
        bo_health = [
            e.payload["new_state"]
            for e in daemon.bus.event_log.events(run_id)
            if e.type == "agent.health.changed" and e.payload.get("agent_id") == "bo"
        ]
        assert ada_health == []
        assert bo_health != []

        # Now bo publishes its candidate -> phase.exit_condition_met fires -> rule_table queues
        # pending_approvals in supervised mode. Advancing another 200s must NOT raise any alerts.
        _submit("bo", "candidate.publish", {"candidate_id": "c-bo", "summary": "done"})
        assert daemon.bus.state_store.projections(run_id).run_state.pending_approvals
        before = len(
            [e for e in daemon.bus.event_log.events(run_id) if e.type == "agent.health.changed"]
        )
        for _ in range(20):
            clock.advance(10.0)
            daemon.scheduler.tick()
        after = len(
            [e for e in daemon.bus.event_log.events(run_id) if e.type == "agent.health.changed"]
        )
        assert after == before
    finally:
        daemon.close()

    # 3. When `require_hypothesis: True` is active in independent_exploration, publishing ONLY
    #    a candidate (without an open hypothesis) does NOT exempt the agent from staleness — so
    #    an agent that forgets `hypothesis.add` gets flagged instead of deadlocking the phase.
    clock2 = ManualClock()
    sessions2 = FakeSessionAdapter()
    daemon2 = SwarmDaemon(
        storage=None,
        session_port=sessions2,
        drivers={"fake": FakeHarnessDriver("fake")},
        clock=clock2,
        staleness=StalenessThresholds(
            watch_interval_s=10.0,
            idle_no_progress_s=60.0,
            no_liveness_s=1000.0,
            phase_grace_s=20.0,
        ),
    )
    run_id2 = RunId("run_phase_aware_req_hyp")
    seq2 = 0

    def _submit2(
        actor_id: str,
        primitive: str,
        params: dict[str, Any],
        *,
        kind: ActorKind = ActorKind.SWARM_AGENT,
        mode: PrimitiveMode = PrimitiveMode.COMMAND,
    ) -> CommandReply:
        nonlocal seq2
        seq2 += 1
        return daemon2.bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId(f"env_rh_{seq2}"),
                command_id=CommandId(f"cmd_rh_{seq2}"),
                run_id=run_id2,
                actor=Actor(kind=kind, id=actor_id),
                mode=mode,
                primitive=primitive,
                params=params,
            )
        )

    try:
        _submit2(
            "albert",
            "run.create",
            {"aim": "strict explore", "approval_mode": "autonomous"},
            kind=ActorKind.USER,
        )
        daemon2.objective_manager.start_intake(run_id2, actor=USER, spawn_agents=False)
        _submit2("intake-1", "objective.propose", {"statement": "s"}, mode=PrimitiveMode.PROPOSAL)
        _submit2(
            "intake-1",
            "config.propose",
            {
                "topology": "mesh",
                "interaction": "independent_exploration",
                "interaction_config": {"min_proposals": 2, "require_hypothesis": True},
                "decision": "majority",
                "agents": [
                    {"agent_id": "ada", "harness": "fake", "model": "default"},
                    {"agent_id": "bo", "harness": "fake", "model": "default"},
                ],
            },
            mode=PrimitiveMode.PROPOSAL,
        )
        # ada submits BOTH hypothesis + candidate; bo submits ONLY candidate.
        _submit2("ada", "hypothesis.add", {"hypothesis_id": "h-ada", "statement": "hyp"})
        _submit2("ada", "candidate.publish", {"candidate_id": "c-ada", "summary": "done"})
        _submit2("bo", "candidate.publish", {"candidate_id": "c-bo", "summary": "done"})
        for aid in ("ada", "bo"):
            sid = daemon2.agent_manager.session_id_for(run_id2, aid)
            assert sid is not None
            seq2 += 1
            daemon2.agent_manager.ingest_session_event(
                SessionEvent(
                    seq=seq2,
                    kind=SessionEventKind.STATUS,
                    session_id=sid,
                    run_id=run_id2,
                    state=SessionState.IDLE,
                ),
                agent_id=aid,
            )
        for _ in range(8):
            clock2.advance(10.0)
            daemon2.scheduler.tick()
        ada_h = [
            e.payload["new_state"]
            for e in daemon2.bus.event_log.events(run_id2)
            if e.type == "agent.health.changed" and e.payload.get("agent_id") == "ada"
        ]
        bo_h = [
            e.payload["new_state"]
            for e in daemon2.bus.event_log.events(run_id2)
            if e.type == "agent.health.changed" and e.payload.get("agent_id") == "bo"
        ]
        assert ada_h == []
        assert bo_h == ["stalled"]
    finally:
        daemon2.close()


@pytest.mark.integration
def test_targeted_peer_review_staleness_admits_concurrently_published_candidates(
    tmp_path: Path,
) -> None:
    r = _Run(tmp_path, agents=("ada", "bo", "cy"), run_id="run_targeted_pr_stale")
    try:
        # Phase 1 candidate approved by `ada` and `bo` (not `cy`, so no unanimity yet) before
        # switching into a targeted peer_review.
        r.send("ada", "candidate.publish", {"candidate_id": "old-cand", "summary": "old"})
        r.send("ada", "candidate.approve", {"candidate_id": "old-cand", "revision": 1})
        r.send("bo", "candidate.approve", {"candidate_id": "old-cand", "revision": 1})
        r.send("ada", "candidate.publish", {"candidate_id": "synth-1", "summary": "synth 1"})

        # Switch to targeted peer_review focused on `synth-1`.
        r.send(
            "albert",
            "interaction.switch",
            {
                "protocol": "peer_review",
                "config": {"candidate_ids": ["synth-1"], "count_author_approval": True},
            },
            kind=ActorKind.USER,
        )
        # Concurrently, `bo` publishes `synth-2` during targeted peer_review; `ada` approves
        # `synth-2` (admitted target) while `bo` only approved stale `old-cand`.
        r.send("bo", "candidate.publish", {"candidate_id": "synth-2", "summary": "synth 2"})
        r.send("ada", "candidate.approve", {"candidate_id": "synth-2", "revision": 1})
        r.session_state("ada", SessionState.IDLE)
        r.session_state("bo", SessionState.IDLE)

        r.advance(80.0)
        assert r.health("ada") == []
        assert r.health("bo")[0] == ("stalled", "idle_no_progress")
    finally:
        r.close()
