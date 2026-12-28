"""M6-T4 integration: provider-limit classification, fallback ladder, continuity, budget.

DoD (project.md): limit fixtures go through the fallback ladder; the candidate and its context
survive a reroute; no budget leaks (arch §11.1.1, ADR 0012).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from swarmh.adapters.harness_fake import FakeHarnessDriver
from swarmh.adapters.session_fake import FakeSessionAdapter
from swarmh.adapters.storage_sqlite import SqliteStorageAdapter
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
    LimitCapabilities,
    LimitKind,
    PrimitiveMode,
    RunId,
    SessionEvent,
    SessionEventKind,
    SessionState,
    StalenessThresholds,
)
from swarmh.core.kernel import ManualClock, ReplayEngine

USER = Actor(kind=ActorKind.USER, id="albert")

ALTERNATES = {"ada": [{"harness": "codex", "model": "sol"}, {"harness": "agy", "model": "neon"}]}


class _Run:
    def __init__(
        self,
        tmp_path: Path,
        *,
        limits: dict[str, Any] | None = None,
        agents: tuple[str, ...] = ("ada", "bo", "cy"),
        drivers: dict[str, FakeHarnessDriver] | None = None,
        storage: bool = False,
        staleness: StalenessThresholds | None = None,
    ) -> None:
        self.ws = tmp_path / "ws"
        self.ws.mkdir(exist_ok=True)
        self.clock = ManualClock()
        self.sessions = FakeSessionAdapter()
        self.storage = SqliteStorageAdapter(tmp_path / "runs") if storage else None
        harnesses = ("claude", "codex", "agy")
        self.daemon = SwarmDaemon(
            storage=self.storage,
            session_port=self.sessions,
            drivers=drivers or {h: FakeHarnessDriver(h) for h in harnesses},
            clock=self.clock,
            staleness=staleness,
        )
        self.run = RunId("run_limits")
        self._seq = 0
        self._sev = 0
        self.send(
            "albert",
            "run.create",
            {"aim": "aim", "approval_mode": "autonomous"},
            kind=ActorKind.USER,
        )
        self.daemon.objective_manager.start_intake(self.run, actor=USER, spawn_agents=False)
        self.send("intake-1", "objective.propose", {"statement": "s"}, mode=PrimitiveMode.PROPOSAL)
        reply = self.send(
            "intake-1",
            "config.propose",
            {
                "topology": "blackboard",
                "interaction": "peer_review",
                "decision": "unanimity",
                "control_policy": "static",
                "control_policy_config": {
                    "phases": [{"decide_on_exit": True}],
                    "limits": {"alternates": ALTERNATES, **(limits or {})},
                },
                "agents": [
                    {
                        "agent_id": a,
                        "harness": "claude",
                        "model": "opus",
                        "effort": "max",
                        "options": {"cwd": str(self.ws)},
                    }
                    for a in agents
                ],
            },
            mode=PrimitiveMode.PROPOSAL,
        )
        assert reply.status is CommandStatus.ACCEPTED, reply.reason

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

    def sid(self, agent_id: str) -> str:
        sid = self.daemon.agent_manager.session_id_for(self.run, agent_id)
        assert sid is not None
        return sid

    def limit(self, agent_id: str, kind: LimitKind, *, retry_after: float | None = None) -> None:
        sid = self.sid(agent_id)
        self.sessions.simulate_limit(sid, kind, retry_after_s=retry_after)
        self._sev += 1
        self.daemon.agent_manager.ingest_session_event(
            SessionEvent(
                seq=self._sev,
                session_id=sid,
                kind=SessionEventKind.LIMIT,
                run_id=self.run,
                state=SessionState.ERROR,
                limit=kind,
                retry_after_s=retry_after,
                reason=f"provider says {kind.value}",
            )
        )

    def usage(self, agent_id: str, tokens: int, cost: float) -> None:
        reply = self.send(
            "usage_meter",
            "agent.usage",
            {"agent_id": agent_id, "input_tokens": tokens, "output_tokens": 0, "cost_usd": cost},
            kind=ActorKind.SERVICE,
        )
        assert reply.status is CommandStatus.ACCEPTED, reply.reason

    def advance(self, seconds: float) -> None:
        self.clock.advance(seconds)
        self.daemon.scheduler.tick()

    def events(self, event_type: str) -> list[Event]:
        return [e for e in self.daemon.bus.event_log.events(self.run) if e.type == event_type]

    def close(self) -> None:
        self.daemon.close()


@pytest.fixture
def run(tmp_path: Path) -> Any:
    r = _Run(tmp_path)
    yield r
    r.close()


@pytest.mark.integration
def test_limit_is_classified_and_counted_per_pairing(run: _Run) -> None:
    run.limit("bo", LimitKind.RATE_LIMIT, retry_after=12.5)
    (ev,) = run.events("limit.detected")
    assert ev.actor.id == "limit_watcher"
    assert ev.payload["limit_kind"] == "rate_limit"
    assert ev.payload["retry_after_seconds"] == 12.5
    assert (ev.payload["harness"], ev.payload["model"], ev.payload["occurrence"]) == (
        "claude",
        "opus",
        1,
    )
    run.limit("cy", LimitKind.RATE_LIMIT)
    key = ev.payload["pairing"]
    assert run.proj().health.limits[key] == {"rate_limit": 2}
    assert run.events("limit.detected")[-1].payload["occurrence"] == 2


@pytest.mark.integration
def test_rate_limit_ladder_retry_with_hint_then_reroute_then_reduce(
    run: _Run,
) -> None:
    run.send("ada", "candidate.publish", {"candidate_id": "doc", "summary": "draft one"})
    run.send("bo", "candidate.approve", {"candidate_id": "doc", "revision": 1})
    run.usage("ada", 1000, 0.10)
    first_sid = run.sid("ada")

    # Rung 1: retry after the provider's hint, under the bus clock.
    run.limit("ada", LimitKind.RATE_LIMIT, retry_after=30.0)
    (sched,) = run.events("agent.restart.scheduled")
    assert sched.payload["delay_seconds"] == 30.0
    run.advance(29.0)
    assert run.events("agent.restarted") == []
    run.advance(1.0)
    (restarted,) = run.events("agent.restarted")
    assert restarted.payload["reason"] == "limit.rate_limit: retry 1"
    assert run.sid("ada") != first_sid
    run.usage("ada", 500, 0.05)

    # Rung 2 (no progress in between): reroute to the first declared alternate, with continuity.
    run.limit("ada", LimitKind.RATE_LIMIT)
    (replaced,) = run.events("pairing.replaced")
    assert replaced.payload["reason"] == "limit.rate_limit"
    assert (replaced.payload["harness"], replaced.payload["model"]) == ("codex", "sol")
    assert replaced.payload["options"]["cwd"] == str(run.ws), "worktree inherited"
    assert replaced.payload["effort"] == "max", "effort inherited"
    proj = run.proj()
    rec = proj.roster.agents["ada"]
    assert (rec.harness, rec.model) == ("codex", "sol")
    cand = proj.candidates.candidates["doc"]
    assert cand.author_id == "ada"
    assert "bo" in cand.to_dict()["approvals"], "peer approvals survive the reroute"
    new_sid = run.sid("ada")
    got = run.sessions.received_messages(new_sid)
    assert got, "continuation prompt delivered to the new session"
    assert "candidate 'doc' at revision 1: draft one" in got[-1]
    assert "rate_limit" in got[-1]

    # Budget is charged to the same agent across sessions (nothing reset by restart/reroute).
    run.usage("ada", 250, 0.025)
    by_agent = run.proj().budget.by_agent["ada"]
    assert by_agent.to_dict()["input_tokens"] == 1750
    assert run.proj().budget.used_cost_usd == pytest.approx(0.175)

    # Rung 3: reduce (3 active > min 1) — relieves the shared rate limit.
    run.limit("ada", LimitKind.RATE_LIMIT)
    (killed,) = run.events("agent.killed")
    assert (killed.payload["agent_id"], killed.payload["reason"]) == ("ada", "limit.rate_limit")


@pytest.mark.integration
def test_exhausted_ladder_escalates_and_pauses_once(tmp_path: Path) -> None:
    r = _Run(tmp_path, limits={"ladders": {"model_unavailable": ["reroute"]}, "alternates": {}})
    try:
        sid_before = r.sid("bo")
        r.limit("bo", LimitKind.MODEL_UNAVAILABLE)
        (esc,) = r.events("run.escalated")
        assert esc.payload["severity"] == "critical"
        assert "limit.model_unavailable on claude/opus for 'bo'" in esc.payload["reason"]
        assert r.proj().run_state.status == "paused"
        # Hard pause stops the session; even if an in-flight limit arrives for the old sid,
        # no second escalation is emitted while paused.
        assert r.sessions.list_sessions(run_id=r.run) == ()
        r.daemon.agent_manager.ingest_session_event(
            SessionEvent(
                seq=99,
                session_id=sid_before,
                kind=SessionEventKind.LIMIT,
                run_id=r.run,
                state=SessionState.ERROR,
                limit=LimitKind.MODEL_UNAVAILABLE,
                reason="provider says model_unavailable",
            ),
            agent_id="bo",
        )
        assert len(r.events("run.escalated")) == 1
    finally:
        r.close()


@pytest.mark.integration
def test_transient_errors_back_off_exponentially(tmp_path: Path) -> None:
    r = _Run(
        tmp_path,
        limits={
            "ladders": {"transient_error": ["retry", "retry", "retry"]},
            "backoff_base_seconds": 4,
        },
    )
    try:
        delays = []
        for _ in range(3):
            r.limit("cy", LimitKind.TRANSIENT_ERROR)
            delays.append(r.events("agent.restart.scheduled")[-1].payload["delay_seconds"])
            r.advance(delays[-1])
        assert delays == [4.0, 8.0, 16.0]
        assert len(r.events("agent.restarted")) == 3
    finally:
        r.close()


@pytest.mark.integration
def test_context_window_compacts_and_restarts_with_continuation(run: _Run) -> None:
    run.send("bo", "candidate.publish", {"candidate_id": "plan", "summary": "v1"})
    run.send("bo", "candidate.object", {"candidate_id": "plan", "revision": 1, "reason": "x"})
    old = run.sid("bo")
    run.limit("bo", LimitKind.CONTEXT_WINDOW_EXCEEDED)
    (restarted,) = run.events("agent.restarted")
    assert restarted.payload["reason"] == "limit.context_window_exceeded: compact"
    assert "candidate 'plan' at revision 1: v1" in restarted.payload["continuation"]
    assert run.sid("bo") != old
    assert run.sessions.received_messages(run.sid("bo"))[-1] == restarted.payload["continuation"]
    # Same pairing: compaction is not a reroute.
    assert run.events("pairing.replaced") == []
    assert run.proj().roster.agents["bo"].harness == "claude"


@pytest.mark.integration
def test_capability_descriptor_rules_out_compaction(tmp_path: Path) -> None:
    no_compact = LimitCapabilities(detects=tuple(LimitKind), fallbacks=("retry",), retry_hint=True)
    drivers = {
        "claude": FakeHarnessDriver(
            "claude", descriptor_overrides={"limits": no_compact.to_dict()}
        ),
        "codex": FakeHarnessDriver("codex"),
        "agy": FakeHarnessDriver("agy"),
    }
    r = _Run(tmp_path, drivers=drivers)
    try:
        r.limit("ada", LimitKind.CONTEXT_WINDOW_EXCEEDED)
        assert [e for e in r.events("agent.restarted")] == []
        (replaced,) = r.events("pairing.replaced")
        assert replaced.payload["harness"] == "codex"
    finally:
        r.close()


@pytest.mark.integration
def test_progress_resets_the_ladder(run: _Run) -> None:
    run.limit("ada", LimitKind.QUOTA_EXHAUSTED)
    assert run.events("pairing.replaced")[-1].payload["model"] == "sol"
    run.send("ada", "blackboard.post", {"topic": "t", "body": "back at work"})
    run.limit("ada", LimitKind.QUOTA_EXHAUSTED)
    # Reset to rung 1 (reroute) — to the next unused alternate, not back to the first.
    assert run.events("pairing.replaced")[-1].payload["model"] == "neon"
    assert run.events("agent.killed") == []


@pytest.mark.integration
def test_budget_exhaustion_blocks_redispatch_and_escalates(run: _Run) -> None:
    reply = run.send("albert", "budget.set", {"max_cost_usd": 1.0}, kind=ActorKind.USER)
    assert reply.status is CommandStatus.ACCEPTED, reply.reason
    run.usage("ada", 9000, 1.0)
    run.limit("ada", LimitKind.RATE_LIMIT, retry_after=5.0)
    assert run.events("agent.restart.scheduled") == []
    assert run.events("pairing.replaced") == []
    # rate_limit ladder: retry/reroute skipped (budget), reduce still applies.
    assert [e.payload["agent_id"] for e in run.events("agent.killed")] == ["ada"]
    run.limit("bo", LimitKind.MODEL_UNAVAILABLE)
    (esc,) = run.events("run.escalated")
    assert "budget exhausted" in esc.payload["reason"]
    # The governor enforces the same rule for any actor, including a direct user restart.
    direct = run.send("albert", "agent.restart", {"agent_id": "cy"}, kind=ActorKind.USER)
    assert direct.status is CommandStatus.REJECTED
    assert direct.error_code == "budget_exceeded"
    # Raising the budget is always possible.
    raised = run.send("albert", "budget.set", {"max_cost_usd": 5.0}, kind=ActorKind.USER)
    assert raised.status is CommandStatus.ACCEPTED


@pytest.mark.integration
def test_limit_does_not_also_trigger_staleness_recovery(tmp_path: Path) -> None:
    r = _Run(
        tmp_path,
        staleness=StalenessThresholds(
            watch_interval_s=10.0, idle_no_progress_s=1000.0, phase_grace_s=0.0
        ),
    )
    try:
        r.limit("ada", LimitKind.RATE_LIMIT, retry_after=60.0)
        sid = r.sid("ada")
        r._sev += 1
        r.daemon.agent_manager.ingest_session_event(
            SessionEvent(
                seq=r._sev,
                session_id=sid,
                kind=SessionEventKind.STATUS,
                run_id=r.run,
                state=SessionState.ERROR,
                reason="rate limited",
            ),
            agent_id="ada",
        )
        r.advance(30.0)
        assert [e for e in r.events("agent.health.changed") if e.payload["agent_id"] == "ada"] == []
        r.advance(30.0)
        assert len(r.events("agent.restarted")) == 1
    finally:
        r.close()


@pytest.mark.integration
def test_limit_projection_replays_identically_from_sqlite(tmp_path: Path) -> None:
    r = _Run(tmp_path, storage=True)
    try:
        r.limit("ada", LimitKind.RATE_LIMIT, retry_after=3.0)
        r.advance(3.0)
        r.limit("ada", LimitKind.RATE_LIMIT)
        assert r.storage is not None
        live = json.dumps(r.proj().to_dict(), sort_keys=True)
        r.storage.delete_projections(r.run)
        replayed = ReplayEngine(r.storage).replay(r.run, after_seq=0)
        assert json.dumps(replayed.projections.to_dict(), sort_keys=True) == live
    finally:
        r.close()
        if r.storage is not None:
            r.storage.close()


@pytest.mark.integration
def test_manual_reroute_during_backoff_cancels_the_pending_retry(run: _Run) -> None:
    run.limit("cy", LimitKind.RATE_LIMIT, retry_after=20.0)
    assert len(run.events("agent.restart.scheduled")) == 1
    reply = run.send(
        "albert",
        "pairing.replace",
        {"agent_id": "cy", "harness": "agy", "model": "neon", "reason": "operator reroute"},
        kind=ActorKind.USER,
    )
    assert reply.status is CommandStatus.ACCEPTED, reply.reason
    run.advance(60.0)
    assert run.events("agent.restarted") == []
    assert [t.kind for t in run.daemon.scheduler.active_timers(run.run)].count("limit_retry") == 0
