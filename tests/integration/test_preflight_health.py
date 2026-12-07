"""M6-T2 integration: preflight `health.check` gates spawning (arch §10.2.1, ADR 0010).

DoD: healthy / degraded / unhealthy fixtures; no real phase starts on an unhealthy pairing.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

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
    PrimitiveMode,
    RunId,
)
from swarm_harness.core.kernel import ManualClock, ReplayEngine

USER = Actor(kind=ActorKind.USER, id="albert")
INTAKE = Actor(kind=ActorKind.SWARM_AGENT, id="intake-1")


class _Env:
    def __init__(self, tmp_path: Path, *, storage: bool = False, **daemon_kw: Any) -> None:
        self.ws = tmp_path / "ws"
        self.ws.mkdir(exist_ok=True)
        self.clock = ManualClock()
        self.sessions = FakeSessionAdapter()
        self.claude = FakeHealthChecker("claude")
        self.codex = FakeHealthChecker("codex")
        self.storage = SqliteStorageAdapter(tmp_path / "runs") if storage else None
        kw: dict[str, Any] = {"health_checkers": {"claude": self.claude, "codex": self.codex}}
        kw.update(daemon_kw)
        self.daemon = SwarmDaemon(
            storage=self.storage,
            session_port=self.sessions,
            drivers={h: FakeHarnessDriver(h) for h in ("claude", "codex", "agy")},
            clock=self.clock,
            **kw,
        )
        self._seq = 0

    def send(
        self,
        run_id: RunId,
        primitive: str,
        params: dict[str, Any],
        *,
        actor: Actor = USER,
        mode: PrimitiveMode = PrimitiveMode.COMMAND,
    ) -> CommandReply:
        self._seq += 1
        return self.daemon.bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId(f"env_{run_id}_{self._seq:04d}"),
                command_id=CommandId(f"cmd_{run_id}_{self._seq:04d}"),
                run_id=run_id,
                actor=actor,
                mode=mode,
                primitive=primitive,
                params=params,
            )
        )

    def agent(self, aid: str, harness: str, model: str, **extra: Any) -> dict[str, Any]:
        return {
            "agent_id": aid,
            "harness": harness,
            "model": model,
            "options": {"cwd": str(self.ws)},
            **extra,
        }

    def start(self, run_id: RunId, agents: list[dict[str, Any]]) -> CommandReply:
        self.send(run_id, "run.create", {"aim": "aim", "approval_mode": "autonomous"})
        self.daemon.objective_manager.start_intake(run_id, actor=USER, spawn_agents=False)
        self.send(
            run_id,
            "objective.propose",
            {"statement": "s"},
            actor=INTAKE,
            mode=PrimitiveMode.PROPOSAL,
        )
        return self.send(
            run_id,
            "config.propose",
            {
                "topology": "blackboard",
                "interaction": "peer_review",
                "decision": "unanimity",
                "agents": agents,
            },
            actor=INTAKE,
            mode=PrimitiveMode.PROPOSAL,
        )

    def events(self, run_id: RunId, event_type: str) -> list[Event]:
        return [e for e in self.daemon.bus.event_log.events(run_id) if e.type == event_type]

    def close(self) -> None:
        self.daemon.close()
        if self.storage is not None:
            self.storage.close()


@pytest.fixture
def env(tmp_path: Path) -> Any:
    e = _Env(tmp_path)
    yield e
    e.close()


@pytest.mark.integration
def test_healthy_pairings_spawn_with_verdict_recorded_and_probe_budgeted(env: _Env) -> None:
    run = RunId("run_pf_healthy")
    env.start(run, [env.agent("ada", "claude", "opus"), env.agent("bo", "codex", "sol")])

    proj = env.daemon.bus.state_store.projections(run)
    assert proj.run_state.status == "running"
    assert proj.run_state.interaction_protocol == "peer_review"
    assert sorted(proj.roster.agents) == ["ada", "bo"]
    spawned = {e.payload["agent_id"]: e.payload for e in env.events(run, "agent.spawned")}
    assert {a: p["health_verdict"] for a, p in spawned.items()} == {
        "ada": "healthy",
        "bo": "healthy",
    }
    # Preflight strictly precedes spawning and the interaction switch.
    types = [e.type for e in env.daemon.bus.event_log.events(run)]
    assert max(i for i, t in enumerate(types) if t == "health.checked") < types.index(
        "agent.spawned"
    )
    assert types.index("agent.spawned") < types.index("interaction.switched")
    assert proj.budget.health_probes == 2
    assert proj.budget.used_cost_usd == pytest.approx(0.002)


@pytest.mark.integration
def test_degraded_pairing_proceeds_with_limitation_recorded(env: _Env) -> None:
    run = RunId("run_pf_degraded")
    env.codex.script("sol", "degraded", missing_capabilities=("cost_reporting",))
    env.start(run, [env.agent("ada", "claude", "opus"), env.agent("bo", "codex", "sol")])

    proj = env.daemon.bus.state_store.projections(run)
    assert proj.run_state.status == "running"
    bo = next(e.payload for e in env.events(run, "agent.spawned") if e.payload["agent_id"] == "bo")
    assert bo["health_verdict"] == "degraded"
    rec = proj.health.results[bo["health_check_id"]]
    assert rec["missing_capabilities"] == ["cost_reporting"]
    status = env.send(run, "health.status", {"agent_id": "bo"}).result
    assert [v["verdict"] for v in status["preflight"].values()] == ["degraded"]


@pytest.mark.integration
def test_unhealthy_primary_falls_back_to_declared_alternate_pairing(env: _Env) -> None:
    run = RunId("run_pf_fallback")
    env.claude.script("opus", "unhealthy", detail="model not entitled")
    env.start(
        run,
        [
            env.agent(
                "ada",
                "claude",
                "opus",
                effort="max",
                fallbacks=[
                    {"harness": "claude", "model": "opus", "effort": "max"},
                    {"harness": "codex", "model": "sol", "effort": "high"},
                ],
            ),
            env.agent("bo", "codex", "sol"),
        ],
    )

    proj = env.daemon.bus.state_store.projections(run)
    assert proj.run_state.status == "running"
    ada = proj.roster.agents["ada"]
    assert (ada.harness, ada.model, ada.effort) == ("codex", "sol", "high")
    verdicts = [
        (e.payload["harness"], e.payload["model"], e.payload["verdict"], e.payload["cached"])
        for e in env.events(run, "health.checked")
        if e.payload.get("agent_id") == "ada"
    ]
    # Primary unhealthy; identical fallback (same effort) served from cache; codex/sol at effort
    # 'high' is a different cache key from bo's codex/sol, so it is probed.
    assert verdicts == [
        ("claude", "opus", "unhealthy", False),
        ("claude", "opus", "unhealthy", True),
        ("codex", "sol", "healthy", False),
    ]
    gate = env.daemon.objective_manager.preflight_gate_state(run)
    assert gate is not None
    assert gate["finished"]
    assert gate["agents"]["ada"]["candidate_index"] == 2


@pytest.mark.integration
def test_unhealthy_without_fallback_escalates_pauses_and_starts_nothing(env: _Env) -> None:
    run = RunId("run_pf_unhealthy")
    env.codex.script("sol", "unhealthy")
    env.start(run, [env.agent("ada", "claude", "opus"), env.agent("bo", "codex", "sol")])

    proj = env.daemon.bus.state_store.projections(run)
    assert proj.run_state.status == "paused"
    assert env.events(run, "agent.spawned") == []
    assert env.events(run, "interaction.switched") == []
    assert env.sessions.list_sessions(run_id=run) == ()
    (esc,) = env.events(run, "run.escalated")
    assert esc.payload["severity"] == "critical"
    assert "bo" in esc.payload["reason"]
    assert "codex/sol=unhealthy" in esc.payload["reason"]

    # Defense in depth: a direct spawn of the unhealthy pairing is refused.
    direct = env.send(run, "agent.spawn", env.agent("bo", "codex", "sol"))
    assert direct.status is CommandStatus.REJECTED
    assert direct.error_code == "unhealthy_pairing"


@pytest.mark.integration
def test_verdict_cache_hits_across_runs_and_invalidates_on_dir_version_and_ttl(
    env: _Env,
) -> None:
    agents = [env.agent("ada", "claude", "opus")]
    env.start(RunId("run_pf_c1"), agents)
    assert env.claude.preflight_calls == 1

    run2 = RunId("run_pf_c2")
    env.start(run2, agents)
    assert env.claude.preflight_calls == 1, "second run must not pay the probe again"
    (checked,) = env.events(run2, "health.checked")
    assert checked.payload["cached"] is True
    assert env.daemon.bus.state_store.projections(run2).budget.health_probes == 0

    env.claude.set_directory_fingerprint(str(env.ws), "changed")
    env.start(RunId("run_pf_c3"), agents)
    assert env.claude.preflight_calls == 2

    env.claude.set_version("fake-2.0.0")
    env.start(RunId("run_pf_c4"), agents)
    assert env.claude.preflight_calls == 3

    env.clock.advance(3601.0)
    env.start(RunId("run_pf_c5"), agents)
    assert env.claude.preflight_calls == 4


@pytest.mark.integration
def test_missing_checker_is_degraded_and_crashing_checker_is_unhealthy_uncached(
    env: _Env,
) -> None:
    run = RunId("run_pf_edge")
    env.claude.script("boom", "unhealthy", raise_error=True, detail="probe crashed")
    env.start(
        run,
        [env.agent("ada", "claude", "boom"), env.agent("di", "agy", "gemini")],
    )
    results = {e.payload["agent_id"]: e.payload for e in env.events(run, "health.checked")}
    assert results["di"]["verdict"] == "degraded"
    assert results["di"]["items"][0]["name"] == "no_health_checker"
    assert results["ada"]["verdict"] == "unhealthy"
    assert results["ada"]["items"][0]["name"] == "checker_error"
    assert env.daemon.bus.state_store.projections(run).run_state.status == "paused"

    env.claude.script("boom", "healthy")
    run2 = RunId("run_pf_edge2")
    env.start(run2, [env.agent("ada", "claude", "boom")])
    assert env.daemon.bus.state_store.projections(run2).run_state.status == "running"


@pytest.mark.integration
def test_require_preflight_rejects_spawn_without_verdict(tmp_path: Path) -> None:
    e = _Env(tmp_path, health_checkers=None, require_preflight=True)
    try:
        run = RunId("run_pf_required")
        e.send(run, "run.create", {"aim": "a", "approval_mode": "autonomous"})
        reply = e.send(run, "agent.spawn", e.agent("ada", "claude", "opus"))
        assert reply.status is CommandStatus.REJECTED
        assert reply.error_code == "preflight_required"

        ok = e.send(
            run, "health.check", {"harness": "claude", "model": "opus", "working_dir": str(e.ws)}
        )
        assert ok.status is CommandStatus.ACCEPTED
        spawned = e.send(run, "agent.spawn", e.agent("ada", "claude", "opus"))
        assert spawned.status is CommandStatus.ACCEPTED
    finally:
        e.close()


@pytest.mark.integration
def test_preflight_run_replays_identically_from_sqlite(tmp_path: Path) -> None:
    import json

    e = _Env(tmp_path, storage=True)
    try:
        run = RunId("run_pf_replay")
        e.claude.script("opus", "unhealthy")
        e.start(
            run,
            [
                e.agent("ada", "claude", "opus", fallbacks=[{"harness": "codex", "model": "sol"}]),
                e.agent("bo", "codex", "sol"),
            ],
        )
        assert e.storage is not None
        live = json.dumps(e.daemon.bus.state_store.projections(run).to_dict(), sort_keys=True)
        e.storage.delete_projections(run)
        replayed = ReplayEngine(e.storage).replay(run, after_seq=0)
        assert json.dumps(replayed.projections.to_dict(), sort_keys=True) == live
    finally:
        e.close()
