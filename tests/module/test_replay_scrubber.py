"""M9-T5: the replay scrubber reproduces the live projections at every sequence point."""

from __future__ import annotations

from typing import Any

import pytest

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
    Event,
    PrimitiveMode,
    RunId,
)
from swarm_harness.core.kernel import ReplayScrubber

RUN = RunId("run_scrub")


def _drive() -> tuple[list[Event], dict[int, dict[str, Any]]]:
    """Run ~100 commands through a daemon, capturing the live projections after every event."""
    daemon = SwarmDaemon(
        storage=InMemoryStorageAdapter(),
        session_port=FakeSessionAdapter(),
        drivers={"codex": FakeHarnessDriver("codex")},
        monitor_staleness=False,
    )
    live: dict[int, dict[str, Any]] = {}

    def capture(event: Event) -> None:
        # A command commits its events atomically and subscribers run after the batch, so
        # the live state is observable only at batch boundaries (the batch's last event).
        proj = daemon.bus.state_store.projections(RUN)
        if event.run_id == RUN and proj.at_seq == event.seq:
            live[event.seq] = proj.as_projection_map()

    unsubscribe = daemon.bus.subscribe(capture)
    n = 0

    def run(actor: Actor, primitive: str, params: dict[str, object]) -> None:
        nonlocal n
        n += 1
        reply = daemon.bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId(f"env_s_{n:04d}"),
                command_id=CommandId(f"cmd_s_{n:04d}"),
                run_id=RUN,
                actor=actor,
                mode=PrimitiveMode.COMMAND,
                primitive=primitive,
                params=params,
            )
        )
        assert reply.status is CommandStatus.ACCEPTED, (primitive, reply.reason)

    user = Actor(ActorKind.USER, "albert")
    try:
        run(user, "run.create", {"aim": "scrub", "approval_mode": "autonomous"})
        roster = [{"agent_id": a, "harness": "codex", "model": "default"} for a in ("ada", "bo")]
        run(user, "agents.expand", {"agents": roster})
        run(user, "topology.reconfigure", {"graph": "blackboard"})
        for i in range(70):
            agent = Actor(ActorKind.SWARM_AGENT, ("ada", "bo")[i % 2])
            run(agent, "hypothesis.add", {"hypothesis_id": f"h{i}", "statement": f"s{i}"})
            if i % 5 == 0:
                run(agent, "candidate.publish", {"candidate_id": f"c{i}", "summary": f"v{i}"})
        run(user, "decision.switch", {"protocol": "majority"})
        unsubscribe()
        return list(daemon.bus.event_log.events(RUN)), live
    finally:
        daemon.close()


@pytest.mark.module
def test_every_frame_equals_the_live_projections_at_that_seq() -> None:
    events, live = _drive()
    assert len(events) > 64  # crosses a checkpoint
    scrubber = ReplayScrubber(RUN, events)
    # Scrub backwards then forwards through the whole run: each frame matches what was live.
    assert len(live) > 64
    order = [*sorted(live, reverse=True), *sorted(live)]
    for seq in order:
        frame = scrubber.frame(seq)
        assert frame.at_seq == seq
        assert frame.event is not None
        assert frame.event.seq == seq
        assert frame.projections.as_projection_map() == live[seq], seq


@pytest.mark.module
def test_frames_report_what_changed_and_timeline_marks_landmarks() -> None:
    events, _ = _drive()
    scrubber = ReplayScrubber(RUN, events)
    assert scrubber.frame(0).event is None
    assert scrubber.frame().at_seq == scrubber.last_seq
    publish = next(e for e in events if e.type == "candidate.published")
    assert "candidates" in scrubber.frame(publish.seq).changed
    hyp = next(e for e in events if e.type == "hypothesis.added")
    assert "shared_state" in scrubber.frame(hyp.seq).changed
    assert "candidates" not in scrubber.frame(hyp.seq).changed
    types = {m["type"] for m in scrubber.timeline()}
    assert {"run.created", "candidate.published", "decision.switched"} <= types
    assert "hypothesis.added" not in types
    assert len(scrubber.timeline(landmarks_only=False)) == len(events)
    with pytest.raises(ValueError, match="at_seq"):
        scrubber.frame(scrubber.last_seq + 1)
