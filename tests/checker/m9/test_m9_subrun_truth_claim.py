"""Checker repro (M9): the claimed sub-run truth gate is not enforced.

`progress/M9.md` (M9-T3 bullet) and ADR 0018 §6 state:

    "The truth-wins invariant still applies to satisficing and **adopted sub-run results**."
    "The parent's truth-wins invariant still applies to the adopted result."

In the code this is false. `TRUTH_BASED_DECISION_PROTOCOLS = {truth_wins, satisficing}`
(core/domain/decision.py:11). The `agentic_subrun` protocol is **not** in that set, so in
`DecisionEngine._handle_result` an adopted sub-run selection falls into the non-truth branch:
if no independent evaluation exists, `found` is None and the candidate is still accepted
(decision_engine.py:226-248). This test drives a real daemon, gets `cand-b` adopted by an
`agentic_subrun` whose candidate has **zero evaluations**, and shows `decision.completed`
accepts it.

This is NOT a violation of arch_summary §9/§11.2 — those name only `truth_wins` and
`satisficing` as truth-based. It is a documentation overstatement, and the milestone's own
DoD claim "the truth-wins invariant still applies to adopted sub-run results" is unmet as
written.
"""

from __future__ import annotations

from collections.abc import Iterator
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
    CommandReply,
    CommandStatus,
    Envelope,
    EnvelopeId,
    PrimitiveMode,
    RunId,
)

RUN = RunId("run_m9_subrun_truth")
USER = Actor(kind=ActorKind.USER, id="albert")


class _Driver:
    def __init__(self) -> None:
        self.daemon = SwarmDaemon(
            storage=InMemoryStorageAdapter(),
            session_port=FakeSessionAdapter(),
            drivers={"codex": FakeHarnessDriver("codex")},
            monitor_staleness=False,
        )
        self.n = 0

    def __call__(
        self, actor: Actor | str, primitive: str, params: dict[str, Any] | None = None
    ) -> CommandReply:
        self.n += 1
        who = actor if isinstance(actor, Actor) else Actor(ActorKind.SWARM_AGENT, actor)
        return self.daemon.bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId(f"env_s_{self.n:04d}"),
                command_id=CommandId(f"cmd_s_{self.n:04d}"),
                run_id=RUN,
                actor=who,
                mode=PrimitiveMode.COMMAND,
                primitive=primitive,
                params=params or {},
            )
        )

    def events(self, run: RunId = RUN, *types: str) -> list[Any]:
        return [e for e in self.daemon.bus.event_log.events(run) if not types or e.type in types]


@pytest.fixture
def d() -> Iterator[_Driver]:
    drv = _Driver()
    assert (
        drv(USER, "run.create", {"aim": "pick", "approval_mode": "autonomous"}).status
        is CommandStatus.ACCEPTED
    )
    for a in ("ada", "bo", "cy"):
        assert (
            drv(
                USER,
                "agents.expand",
                {"agents": [{"agent_id": a, "harness": "codex", "model": "m"}]},
            ).status
            is CommandStatus.ACCEPTED
        )
    assert (
        drv(USER, "topology.reconfigure", {"graph": "blackboard"}).status is CommandStatus.ACCEPTED
    )
    try:
        yield drv
    finally:
        drv.daemon.close()


def test_adopted_subrun_result_bypasses_truth_gate(d: _Driver) -> None:
    # Two candidates. No evaluation.request / evaluation.completed anywhere.
    assert (
        d("ada", "candidate.publish", {"candidate_id": "cand-a", "summary": "a"}).status
        is CommandStatus.ACCEPTED
    )
    assert (
        d("bo", "candidate.publish", {"candidate_id": "cand-b", "summary": "b"}).status
        is CommandStatus.ACCEPTED
    )
    assert d.events(RUN, "evaluation.completed") == [], "precondition: no evaluation exists"

    # Pro-arguments make argument_based pick a winner without any evaluation evidence.
    assert (
        d(
            "bo", "blackboard.post", {"topic": "argument", "body": "b", "tags": ["cand-b", "pro"]}
        ).status
        is CommandStatus.ACCEPTED
    )
    assert (
        d(
            "cy", "blackboard.post", {"topic": "argument", "body": "b", "tags": ["cand-b", "pro"]}
        ).status
        is CommandStatus.ACCEPTED
    )

    assert (
        d(
            USER,
            "decision.switch",
            {"protocol": "agentic_subrun", "config": {"inner_protocol": "argument_based"}},
        ).status
        is CommandStatus.ACCEPTED
    )
    assert d(USER, "decision.request", {"reason": "decide"}).status is CommandStatus.ACCEPTED

    # The child adopted a winner by argument_based (no evaluation). The parent adopts it.
    (completed,) = d.events(RUN, "decision.completed")
    selected = completed.payload.get("selected_candidate_id")
    assert completed.payload["accepted"] is True
    assert selected in {"cand-a", "cand-b"}
    # The claimed gate did not fire: an accepted decision with no verified evaluation.
    assert completed.payload.get("verified_by_eval_id") is None
