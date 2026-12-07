"""Checker probe (M6): does a peer that exits *after* approving rev1, then a new rev2 is
published, abort the run like `swarm-debate.sh`? In the script, an agent whose terminal state is
`exited` while its signoff != current draft aborts the supervisor loop."""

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


@pytest.mark.integration
def test_exit_after_approving_old_revision_then_new_revision_is_published(
    tmp_path: Path,
) -> None:
    r = _Run(tmp_path)
    try:
        r.send("ada", "candidate.publish", {"candidate_id": "brief", "summary": "Draft 1"})
        # bo approves rev 1 then exits.
        r.send("bo", "candidate.approve", {"candidate_id": "brief", "revision": 1})
        r.exit_agent("bo")
        assert r.proj().run_state.status == "running", "exiting after approving rev1 must not abort"

        # Now a new revision is published; bo is gone and will never approve rev2.
        r.send(
            "di",
            "candidate.publish",
            {"candidate_id": "brief", "summary": "Draft 2", "revision": 2},
        )
        r.send("ada", "candidate.approve", {"candidate_id": "brief", "revision": 2})
        r.send("di", "candidate.approve", {"candidate_id": "brief", "revision": 2})
        r.send("ev", "candidate.approve", {"candidate_id": "brief", "revision": 2})
        # Only bo (already gone) is missing on rev2. The prototype would abort here.
        proj = r.proj()
        print("STATUS:", proj.run_state.status, proj.run_state.outcome)
        assert proj.run_state.status == "terminated" and proj.run_state.outcome == "aborted", (
            f"expected abort (bo gone, never approved rev2) but run is {proj.run_state.status}"
        )
    finally:
        r.daemon.close()
