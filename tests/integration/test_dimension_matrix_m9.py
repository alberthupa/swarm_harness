"""M9 integration on fakes: new protocols driven through the full daemon and the bus.

- agentic sub-run decision: parent -> `run.fork(purpose=decision)` -> child decides by
  argument-based selection -> `subrun.report` -> parent adopts it (arch §11.2);
- synthesis interaction completes on a candidate whose citations the bus validated;
- satisficing stays truth-gated at the DecisionEngine (arch §9).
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
    Event,
    PrimitiveMode,
    RunId,
)

RUN = RunId("run_m9_matrix")
USER = Actor(kind=ActorKind.USER, id="albert")
AGENTS = ("ada", "bo", "cy")


class Driver:
    def __init__(self) -> None:
        self.storage = InMemoryStorageAdapter()
        self.daemon = SwarmDaemon(
            storage=self.storage,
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
                envelope_id=EnvelopeId(f"env_m_{self.n:04d}"),
                command_id=CommandId(f"cmd_m_{self.n:04d}"),
                run_id=RUN,
                actor=who,
                mode=PrimitiveMode.COMMAND,
                primitive=primitive,
                params=params or {},
            )
        )

    def events(self, run: RunId = RUN, *types: str) -> list[Event]:
        return [e for e in self.daemon.bus.event_log.events(run) if not types or e.type in types]


def ok(reply: CommandReply) -> CommandReply:
    assert reply.status is CommandStatus.ACCEPTED, (reply.reason, reply.error_code)
    return reply


@pytest.fixture
def d() -> Iterator[Driver]:
    drv = Driver()
    ok(drv(USER, "run.create", {"aim": "pick a parser design", "approval_mode": "autonomous"}))
    roster = [{"agent_id": a, "harness": "codex", "model": "default"} for a in AGENTS]
    ok(drv(USER, "agents.expand", {"agents": roster}))
    ok(drv(USER, "topology.reconfigure", {"graph": "blackboard"}))
    try:
        yield drv
    finally:
        drv.daemon.close()


def _post(d: Driver, who: str, topic: str, *tags: str) -> str:
    reply = ok(d(who, "blackboard.post", {"topic": topic, "body": topic, "tags": list(tags)}))
    return str(reply.result["post_id"])


def test_agentic_subrun_decision_round_trip(d: Driver) -> None:
    ok(d("ada", "candidate.publish", {"candidate_id": "cand-a", "summary": "recursive descent"}))
    ok(d("bo", "candidate.publish", {"candidate_id": "cand-b", "summary": "PEG"}))
    weak = _post(d, "ada", "argument", "cand-a", "pro")
    _post(d, "bo", "argument", "cand-b", "pro")
    _post(d, "cy", "argument", "cand-b", "pro")
    _post(d, "cy", "attack", weak)
    ok(
        d(
            USER,
            "decision.switch",
            {
                "protocol": "agentic_subrun",
                "config": {"inner_protocol": "argument_based", "budget_slice": {"max_turns": 7}},
            },
        )
    )
    ok(d(USER, "decision.request", {"reason": "choose a design"}))

    (forked,) = d.events(RUN, "run.forked")
    assert forked.payload["purpose"] == "decision"
    assert forked.actor == Actor(ActorKind.POLICY, "decision:agentic_subrun")
    child = RunId(str(forked.payload["child_run_id"]))

    # The child decided on its own, by argument-based selection, under its budget slice.
    child_proj = d.daemon.bus.state_store.projections(child)
    assert child_proj.run_state.decision_protocol == "argument_based"
    assert child_proj.budget.max_turns == 7
    (child_decision,) = [
        e for e in d.events(child, "decision.completed") if e.seq > forked.payload["at_seq"]
    ]
    assert child_decision.payload["selected_candidate_id"] == "cand-b"

    # ... and the parent adopted it through `subrun.report` -> `decision.result`.
    (reported,) = d.events(RUN, "subrun.reported")
    assert reported.actor == Actor(ActorKind.SERVICE, "fork_service")
    assert reported.payload["child_run_id"] == str(child)
    (parent_decision,) = d.events(RUN, "decision.completed")
    assert parent_decision.payload["protocol"] == "agentic_subrun"
    assert parent_decision.payload["selected_candidate_id"] == "cand-b"
    assert str(child) in parent_decision.payload["rationale"]


def test_subrun_report_is_internal_and_checks_the_lineage(d: Driver) -> None:
    reply = d(USER, "subrun.report", {"child_run_id": "x", "accepted": True})
    assert reply.status is CommandStatus.REJECTED
    fork_svc = Actor(ActorKind.SERVICE, "fork_service")
    reply = d(fork_svc, "subrun.report", {"child_run_id": "not-my-child", "accepted": True})
    assert reply.error_code == "unknown_subrun"


def test_synthesis_interaction_completes_on_validated_citations(d: Driver) -> None:
    ok(d(USER, "interaction.switch", {"protocol": "synthesis"}))
    ok(d("ada", "candidate.publish", {"candidate_id": "cand-a", "summary": "lexer"}))
    ok(d("bo", "candidate.publish", {"candidate_id": "cand-b", "summary": "parser"}))
    bad = d(
        "cy",
        "candidate.publish",
        {"candidate_id": "syn", "summary": "both", "parent_candidate_ids": ["cand-a", "ghost"]},
    )
    assert bad.error_code == "unknown_parent_candidate"
    assert d.events(RUN, "phase.exit_condition_met") == []
    ok(
        d(
            "cy",
            "candidate.publish",
            {
                "candidate_id": "syn",
                "summary": "both",
                "parent_candidate_ids": ["cand-a", "cand-b"],
            },
        )
    )
    (exit_ev,) = d.events(RUN, "phase.exit_condition_met")
    assert exit_ev.payload["protocol"] == "synthesis"
    assert exit_ev.payload["parent_candidate_ids"] == ["cand-a", "cand-b"]
    revs = d.daemon.bus.state_store.projections(RUN).candidates.candidates["syn"].revisions
    assert revs[-1]["parent_candidate_ids"] == ["cand-a", "cand-b"]


def test_satisficing_selection_is_truth_gated_by_the_engine(d: Driver) -> None:
    ok(d("ada", "candidate.publish", {"candidate_id": "cand-a", "summary": "x"}))
    for agent in ("bo", "cy"):
        ok(d(agent, "candidate.approve", {"candidate_id": "cand-a", "revision": 1}))
    ok(d(USER, "decision.switch", {"protocol": "satisficing"}))
    ok(d(USER, "decision.request", {}))
    (completed,) = d.events(RUN, "decision.completed")
    assert completed.payload["accepted"] is False  # peer applause is not evidence
    forced = d(
        USER, "decision.result", {"selected_candidate_id": "cand-a", "rationale": "trust me"}
    )
    assert forced.error_code == "truth_invariant_violation"
