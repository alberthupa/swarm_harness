"""M6 checker follow-ups (progress/checks/M6-check.md).

Finding 1: a peer that exits after approving an older revision must abort the run once a newer
revision is published (`swarm-debate.sh:270-278` re-checks `approval != current` every tick).
Finding 3: CLOCK reminders must never be addressed to an exited peer (the script's `say_all`
iterates `live` only).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from swarm_harness.adapters.harness_fake import FakeHarnessDriver
from swarm_harness.adapters.session_fake import FakeSessionAdapter
from swarm_harness.core.daemon import SwarmDaemon
from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandReply,
    Envelope,
    EnvelopeId,
    PrimitiveMode,
    RunId,
    SessionEvent,
    SessionEventKind,
    SessionState,
)
from swarm_harness.core.kernel import ManualClock
from swarm_harness.presets import load_preset


class _Run:
    def __init__(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        preset = load_preset("swarm_debate", workspace=str(ws))
        self.sessions = FakeSessionAdapter()
        self.daemon = SwarmDaemon(
            storage=None,
            session_port=self.sessions,
            drivers={h: FakeHarnessDriver(h) for h in ("claude", "codex", "agy", "opencode")},
            clock=ManualClock(),
        )
        self.run = RunId("run_exit_rev2")
        self._seq = 0
        self.send(
            "albert", "run.create", {"aim": "a", "approval_mode": "autonomous"}, kind=ActorKind.USER
        )
        self.daemon.objective_manager.start_intake(
            self.run, actor=Actor(kind=ActorKind.USER, id="albert"), spawn_agents=False
        )
        self.send("intake-1", "objective.propose", preset["objective"], mode=PrimitiveMode.PROPOSAL)
        r = self.send("intake-1", "config.propose", preset["config"], mode=PrimitiveMode.PROPOSAL)
        assert r.status.value == "accepted", r.reason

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
                envelope_id=EnvelopeId(f"env_{self._seq:04d}"),
                command_id=CommandId(f"cmd_{self._seq:04d}"),
                run_id=self.run,
                actor=Actor(kind=kind, id=actor_id),
                mode=mode,
                primitive=primitive,
                params=params,
            )
        )

    def exit_agent(self, agent_id: str) -> None:
        sid = self.daemon.agent_manager.session_id_for(self.run, agent_id)
        assert sid is not None
        self._seq += 1
        self.daemon.agent_manager.ingest_session_event(
            SessionEvent(
                seq=self._seq,
                session_id=sid,
                kind=SessionEventKind.STATUS,
                run_id=self.run,
                state=SessionState.EXITED,
                exit_code=0,
                reason="done",
            ),
            agent_id=agent_id,
        )

    def proj(self) -> Any:
        return self.daemon.bus.state_store.projections(self.run)


def _abort_reason(r: _Run) -> str:
    ev = [e for e in r.daemon.bus.event_log.events(r.run) if e.type == "run.terminated"]
    assert len(ev) == 1
    return str(ev[0].payload.get("reason", ""))


@pytest.mark.integration
def test_departed_peer_aborts_as_soon_as_a_revision_it_cannot_approve_is_published(
    tmp_path: Path,
) -> None:
    r = _Run(tmp_path)
    try:
        r.send("ada", "candidate.publish", {"candidate_id": "brief", "summary": "Draft 1"})
        r.send("bo", "candidate.approve", {"candidate_id": "brief", "revision": 1})
        r.exit_agent("bo")
        assert r.proj().run_state.status == "running"

        r.send("di", "candidate.publish", {"candidate_id": "brief", "summary": "D2", "revision": 2})
        proj = r.proj()
        assert proj.run_state.status == "terminated"
        assert proj.run_state.outcome == "aborted"
        assert "'bo'" in _abort_reason(r) and "before approving the current revision" in (
            _abort_reason(r)
        )
    finally:
        r.daemon.close()


@pytest.mark.integration
def test_departed_peer_does_not_abort_while_its_approval_is_still_current(tmp_path: Path) -> None:
    r = _Run(tmp_path)
    try:
        r.send("ada", "candidate.publish", {"candidate_id": "brief", "summary": "Draft 1"})
        r.send("bo", "candidate.approve", {"candidate_id": "brief", "revision": 1})
        r.exit_agent("bo")
        # Activity that is not a new revision leaves bo's approval current: no abort.
        r.send("ev", "candidate.object", {"candidate_id": "brief", "revision": 1, "reason": "x"})
        r.send("di", "candidate.approve", {"candidate_id": "brief", "revision": 1})
        assert r.proj().run_state.status == "running"
    finally:
        r.daemon.close()


@pytest.mark.integration
def test_clock_reminders_skip_exited_peers(tmp_path: Path) -> None:
    r = _Run(tmp_path)
    try:
        r.send("ada", "candidate.publish", {"candidate_id": "brief", "summary": "Draft 1"})
        r.send("bo", "candidate.approve", {"candidate_id": "brief", "revision": 1})
        r.exit_agent("bo")
        n = len(r.daemon.bus.event_log.events(r.run))
        r.daemon.bus.clock.advance(400)  # type: ignore[attr-defined]
        r.daemon.scheduler.tick()
        to = {
            str(e.payload["agent_id"])
            for e in r.daemon.bus.event_log.events(r.run)[n:]
            if e.type == "agent.directive.sent" and e.actor.id == "interaction:peer_review"
        }
        assert to and "bo" not in to
    finally:
        r.daemon.close()
