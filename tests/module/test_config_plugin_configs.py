"""Module tests: per-dimension plugin configs + interaction CLOCK timer (M6-T1)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from swarm_harness.adapters.harness_fake import FakeHarnessDriver
from swarm_harness.adapters.session_fake import FakeSessionAdapter
from swarm_harness.core.daemon import SwarmDaemon
from swarm_harness.core.domain import (
    INTERACTION_CLOCK_TIMER_KIND,
    Actor,
    ActorKind,
    CommandId,
    CommandReply,
    CommandStatus,
    Envelope,
    EnvelopeId,
    InvalidParamsError,
    PrimitiveMode,
    RunId,
)
from swarm_harness.core.kernel import ManualClock

RUN = RunId("run_cfg_plugin_configs")


class _Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.ws = tmp_path / "ws"
        self.ws.mkdir()
        self.daemon = SwarmDaemon(
            storage=None,
            session_port=FakeSessionAdapter(),
            drivers={"fake": FakeHarnessDriver("fake")},
            clock=ManualClock(),
        )
        self._seq = 0

    def send(
        self,
        primitive: str,
        params: dict[str, Any],
        *,
        actor: Actor | None = None,
        mode: PrimitiveMode = PrimitiveMode.COMMAND,
    ) -> CommandReply:
        self._seq += 1
        return self.daemon.bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId(f"env_{self._seq:04d}"),
                command_id=CommandId(f"cmd_{self._seq:04d}"),
                run_id=RUN,
                actor=actor or Actor(kind=ActorKind.USER, id="albert"),
                mode=mode,
                primitive=primitive,
                params=params,
            )
        )

    def agents(self) -> list[dict[str, Any]]:
        return [
            {"agent_id": a, "harness": "fake", "model": "default", "options": {"cwd": str(self.ws)}}
            for a in ("ada", "bo")
        ]

    def boot(self, **config_extra: Any) -> CommandReply:
        self.send("run.create", {"aim": "aim", "approval_mode": "autonomous"})
        self.daemon.objective_manager.start_intake(
            RUN, actor=Actor(kind=ActorKind.USER, id="albert"), spawn_agents=False
        )
        intake = Actor(kind=ActorKind.SWARM_AGENT, id="intake-1")
        self.send(
            "objective.propose", {"statement": "s"}, actor=intake, mode=PrimitiveMode.PROPOSAL
        )
        return self.send(
            "config.propose",
            {
                "topology": "blackboard",
                "interaction": "peer_review",
                "decision": "unanimity",
                "agents": self.agents(),
                **config_extra,
            },
            actor=intake,
            mode=PrimitiveMode.PROPOSAL,
        )

    def events(self, event_type: str) -> list[dict[str, Any]]:
        log = self.daemon.bus.event_log.events(RUN)
        return [dict(ev.payload) for ev in log if ev.type == event_type]


@pytest.mark.module
def test_plugin_configs_flow_from_config_propose_into_switches_and_policy(
    tmp_path: Path,
) -> None:
    h = _Harness(tmp_path)
    try:
        phases = [{"decision": "unanimity", "decide_on_exit": True}]
        reply = h.boot(
            interaction_config={"count_author_approval": True, "clock_interval_seconds": 30},
            decision_config={"voters": ["ada", "bo"]},
            control_policy="static",
            control_policy_config={"phases": phases},
        )
        assert reply.status is CommandStatus.ACCEPTED, reply.reason

        proj = h.daemon.bus.state_store.projections(RUN)
        cfg = proj.control.latest_config
        assert cfg is not None
        assert dict(cfg.interaction_config) == {
            "count_author_approval": True,
            "clock_interval_seconds": 30,
        }
        assert dict(cfg.decision_config) == {"voters": ["ada", "bo"]}
        assert dict(cfg.control_policy_config) == {"phases": phases}
        assert cfg.to_dict()["control_policy_config"] == {"phases": phases}

        assert h.events("interaction.switched")[-1]["config"]["count_author_approval"] is True
        assert h.events("decision.switched")[-1]["config"] == {"voters": ["ada", "bo"]}
        assert h.daemon.policy_engine.active_plugin(RUN) is not None
        assert proj.control.control_policy_config == {"phases": phases}

        timers = _clock_timers(h)
        assert [(t.kind, t.interval_seconds) for t in timers] == [
            (INTERACTION_CLOCK_TIMER_KIND, 30.0)
        ]

        # Amend inherits unchanged plugin configs and overrides the ones given.
        amended = h.send("config.amend", {"changes": {"decision_config": {"min_voters": 2}}})
        assert amended.status is CommandStatus.ACCEPTED, amended.reason
        latest = h.daemon.bus.state_store.projections(RUN).control.latest_config
        assert latest is not None
        assert dict(latest.decision_config) == {"min_voters": 2}
        assert dict(latest.interaction_config)["clock_interval_seconds"] == 30
        assert dict(latest.control_policy_config) == {"phases": phases}
    finally:
        h.daemon.close()


def _clock_timers(h: _Harness) -> tuple[Any, ...]:
    # The staleness monitor's health_watch timer runs alongside; only the CLOCK is under test.
    return tuple(
        t for t in h.daemon.scheduler.active_timers(RUN) if t.kind == INTERACTION_CLOCK_TIMER_KIND
    )


@pytest.mark.module
def test_non_object_plugin_config_is_rejected_by_registry(tmp_path: Path) -> None:
    h = _Harness(tmp_path)
    try:
        # The registry rejects a non-object before any handler runs (InvalidParamsError).
        with pytest.raises(InvalidParamsError, match="interaction_config"):
            h.boot(interaction_config="fast")
    finally:
        h.daemon.close()


@pytest.mark.module
def test_interaction_clock_rearms_and_disarms_with_protocol_switches(tmp_path: Path) -> None:
    h = _Harness(tmp_path)
    try:
        assert h.boot().status is CommandStatus.ACCEPTED
        assert _clock_timers(h) == ()

        bad = h.send(
            "interaction.switch",
            {"protocol": "peer_review", "config": {"clock_interval_seconds": 0}},
        )
        assert bad.status is CommandStatus.REJECTED
        assert bad.error_code == "invalid_plugin_config"

        ok = h.send(
            "interaction.switch",
            {"protocol": "peer_review", "config": {"clock_interval_seconds": 5}},
        )
        assert ok.status is CommandStatus.ACCEPTED
        assert len(_clock_timers(h)) == 1

        # Switching to a protocol without a clock disarms the previous protocol's timer.
        h.send("interaction.switch", {"protocol": "deliberation"})
        assert _clock_timers(h) == ()
    finally:
        h.daemon.close()
