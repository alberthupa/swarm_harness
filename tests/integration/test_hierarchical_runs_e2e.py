"""End-to-end integration tests for hierarchical, delegation, star, linear & judge-subrun flows."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from swarmh.adapters.harness_fake import FakeHarnessDriver
from swarmh.adapters.session_fake import FakeSessionAdapter
from swarmh.adapters.storage_memory import InMemoryStorageAdapter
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
)
from swarmh.sdk.run_config import plan_start

USER = Actor(kind=ActorKind.USER, id="albert")


class Harness:
    def __init__(self) -> None:
        self.storage = InMemoryStorageAdapter()
        self.sessions = FakeSessionAdapter()
        self.daemon = SwarmDaemon(
            storage=self.storage,
            session_port=self.sessions,
            drivers={
                "agy": FakeHarnessDriver("agy"),
                "codex": FakeHarnessDriver("codex"),
                "opencode": FakeHarnessDriver("opencode"),
            },
            monitor_staleness=False,
        )
        self.n = 0

    def send(
        self,
        run_id: RunId,
        actor: Actor | str,
        primitive: str,
        params: dict[str, Any] | None = None,
    ) -> CommandReply:
        self.n += 1
        who = actor if isinstance(actor, Actor) else Actor(ActorKind.SWARM_AGENT, actor)
        return self.daemon.bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId(f"env_h_{self.n:04d}"),
                command_id=CommandId(f"cmd_h_{self.n:04d}"),
                run_id=run_id,
                actor=who,
                mode=PrimitiveMode.COMMAND,
                primitive=primitive,
                params=params or {},
            )
        )

    def start_from_plan(self, run_id: RunId, plan: dict[str, Any]) -> None:
        ok(
            self.send(
                run_id,
                USER,
                "run.create",
                {"aim": plan["statement"], "approval_mode": "autonomous"},
            )
        )
        ok(self.send(run_id, USER, "objective.propose", {"statement": plan["statement"]}))
        ok(self.send(run_id, USER, "config.propose", plan["config"]))

    def events(self, run_id: RunId, *types: str) -> list[Event]:
        return [e for e in self.daemon.bus.event_log.events(run_id) if not types or e.type in types]


def ok(reply: CommandReply) -> CommandReply:
    assert reply.status is CommandStatus.ACCEPTED, (reply.reason, reply.error_code)
    return reply


@pytest.fixture
def h() -> Iterator[Harness]:
    drv = Harness()
    try:
        yield drv
    finally:
        drv.daemon.close()


def test_hierarchy_delegation_delegated_e2e(h: Harness) -> None:
    run_id = RunId("run_hier_delegated")
    # Note: 'neon' is declared first while 'codex' is alphabetically first.
    plan = plan_start(
        run_id=str(run_id),
        aim="Recommend safe Q1 portfolio options",
        overrides={
            "topology": "hierarchy",
            "interaction": "delegation",
            "agents": [
                {"agent_id": "neon", "harness": "agy", "model": "neon"},
                {"agent_id": "codex", "harness": "codex", "model": "gpt-6.2-sol"},
                {"agent_id": "kimi", "harness": "opencode", "model": "m1"},
            ],
        },
    )
    assert plan["lead"] == "neon"
    assert plan["config"]["decision"] == "delegated"
    h.start_from_plan(run_id, plan)

    # Topology has neon as root with codex & kimi as direct reports (no degenerate empty edges).
    graph = h.daemon.topology_service.current_graph(run_id)
    assert graph.root_agents() == ("neon",)
    assert graph.children_of("neon") == ("codex", "kimi")

    # Brief clearly distinguishes orchestrator vs worker.
    neon_brief = h.daemon.interaction_engine.brief_for(run_id, "neon")
    assert neon_brief["delegator"] == "neon"
    assert neon_brief["children"] == ["codex", "kimi"]
    assert "orchestrator/delegator" in neon_brief["text"]

    codex_brief = h.daemon.interaction_engine.brief_for(run_id, "codex")
    assert codex_brief["parent"] == "neon"
    assert "No tasks are posted yet" in codex_brief["text"]

    # Orchestrator posts two tasks -> reactive wakeups dispatched immediately to workers!
    ok(
        h.send(
            run_id,
            "neon",
            "blackboard.post",
            {"topic": "task", "body": "Research T-bills", "tags": ["t-tbills"]},
        )
    )
    ok(
        h.send(
            run_id,
            "neon",
            "blackboard.post",
            {"topic": "task", "body": "Research equities", "tags": ["t-equities"]},
        )
    )

    directives = [
        e
        for e in h.events(run_id, "agent.directive.sent")
        if "t-tbills" in str(e.payload.get("text", ""))
    ]
    assert {e.payload["agent_id"] for e in directives} == {"codex", "kimi"}

    # Workers claim arbitrary task IDs (no topology_denied!) and resolve them.
    ok(h.send(run_id, "codex", "blackboard.claim", {"item_id": "t-tbills"}))
    ok(h.send(run_id, "kimi", "blackboard.claim", {"item_id": "t-equities"}))

    # Sibling-to-sibling DM is still blocked by hierarchy!
    denied = h.send(run_id, "codex", "message.send", {"to": "kimi", "body": "hi"})
    assert denied.error_code == "topology_denied"

    ok(
        h.send(
            run_id,
            "codex",
            "candidate.publish",
            {"candidate_id": "t-tbills", "summary": "SGOV / 13-week T-bills"},
        )
    )
    ok(
        h.send(
            run_id,
            "kimi",
            "candidate.publish",
            {"candidate_id": "t-equities", "summary": "Broad index drawdown risks"},
        )
    )

    # rule_table transitions delegation -> synthesis (lead-only, still in hierarchy!).
    proj = h.daemon.bus.state_store.projections(run_id)
    assert proj.run_state.interaction_protocol == "synthesis"
    assert proj.topology.graph == "hierarchy"

    # Lead integrates both subtask candidates into a final synthesis candidate.
    ok(
        h.send(
            run_id,
            "neon",
            "candidate.publish",
            {
                "candidate_id": "cand-neon-synth",
                "parent_candidate_ids": ["t-tbills", "t-equities"],
                "summary": (
                    "Use T-bills for 1Q capital preservation; equities only for multi-year horizon."
                ),
            },
        )
    )

    # Delegated decision accepts the lead's synthesis and terminates the run cleanly!
    final_proj = h.daemon.bus.state_store.projections(run_id)
    assert final_proj.run_state.status == "terminated"
    assert final_proj.run_state.outcome == "accepted"
    assert final_proj.run_state.selected_candidate_id == "cand-neon-synth"


def test_hierarchy_delegation_majority_bridges_via_peer_review(h: Harness) -> None:
    run_id = RunId("run_hier_majority")
    plan = plan_start(
        run_id=str(run_id),
        aim="Pick architecture",
        overrides={
            "topology": "hierarchy",
            "interaction": "delegation",
            "decision": "majority",
            "lead": "kimi",
            "agents": [
                {"agent_id": "neon", "harness": "agy", "model": "neon"},
                {"agent_id": "kimi", "harness": "opencode", "model": "m1"},
                {"agent_id": "codex", "harness": "codex", "model": "gpt-6.2-sol"},
            ],
        },
    )
    assert plan["lead"] == "kimi"
    h.start_from_plan(run_id, plan)

    ok(
        h.send(
            run_id, "kimi", "blackboard.post", {"topic": "task", "body": "part 1", "tags": ["p1"]}
        )
    )
    ok(h.send(run_id, "neon", "blackboard.claim", {"item_id": "p1"}))
    ok(
        h.send(
            run_id, "neon", "candidate.publish", {"candidate_id": "p1", "summary": "part 1 done"}
        )
    )

    assert (
        h.daemon.bus.state_store.projections(run_id).run_state.interaction_protocol == "synthesis"
    )
    ok(
        h.send(
            run_id,
            "kimi",
            "candidate.publish",
            {
                "candidate_id": "cand-kimi-synth",
                "parent_candidate_ids": ["p1"],
                "summary": "unified",
            },
        )
    )

    # rule_table opened blackboard + peer_review so all agents can vote under majority!
    proj = h.daemon.bus.state_store.projections(run_id)
    assert proj.topology.graph == "blackboard"
    assert proj.run_state.interaction_protocol == "peer_review"

    for voter in ("kimi", "neon", "codex"):
        ok(
            h.send(
                run_id,
                voter,
                "candidate.approve",
                {"candidate_id": "cand-kimi-synth", "revision": 1},
            )
        )

    final_proj = h.daemon.bus.state_store.projections(run_id)
    assert final_proj.run_state.status == "terminated"
    assert final_proj.run_state.outcome == "accepted"
    assert final_proj.run_state.selected_candidate_id == "cand-kimi-synth"


def test_hierarchy_delegation_agentic_subrun_interactive_judge(h: Harness) -> None:
    run_id = RunId("run_hier_subrun")
    plan = plan_start(
        run_id=str(run_id),
        aim="Draft investment memo",
        overrides={
            "topology": "hierarchy",
            "interaction": "delegation",
            "decision": "agentic_subrun",
            "agents": [
                {"agent_id": "neon", "harness": "agy", "model": "neon"},
                {"agent_id": "codex", "harness": "codex", "model": "gpt-6.2-sol"},
            ],
        },
    )
    h.start_from_plan(run_id, plan)

    ok(
        h.send(
            run_id, "neon", "blackboard.post", {"topic": "task", "body": "research", "tags": ["t1"]}
        )
    )
    ok(h.send(run_id, "codex", "blackboard.claim", {"item_id": "t1"}))
    ok(h.send(run_id, "codex", "candidate.publish", {"candidate_id": "t1", "summary": "findings"}))
    ok(
        h.send(
            run_id,
            "neon",
            "candidate.publish",
            {"candidate_id": "cand-neon-synth", "parent_candidate_ids": ["t1"], "summary": "memo"},
        )
    )

    # Parent forked a decision sub-run with a fresh judge-1 spawned in the child!
    (forked,) = h.events(run_id, "run.forked")
    child_id = RunId(str(forked.payload["child_run_id"]))
    child_proj = h.daemon.bus.state_store.projections(child_id)
    assert "judge-1" in child_proj.roster.agents
    assert child_proj.roster.agents["judge-1"].harness == "codex"  # distinct from lead 'neon'!
    assert child_proj.topology.graph == "blackboard"
    assert child_proj.run_state.decision_protocol == "delegated"
    assert child_proj.run_state.interaction_protocol == "peer_review"

    # Judge approves the synthesis candidate in the child sub-run.
    ok(
        h.send(
            child_id,
            "judge-1",
            "candidate.approve",
            {"candidate_id": "cand-neon-synth", "revision": 1},
        )
    )

    # Child reported back to parent AND terminated cleanly; parent accepted and terminated!
    assert h.daemon.bus.state_store.projections(child_id).run_state.status == "terminated"
    final_parent = h.daemon.bus.state_store.projections(run_id)
    assert final_parent.run_state.status == "terminated"
    assert final_parent.run_state.outcome == "accepted"
    assert final_parent.run_state.selected_candidate_id == "cand-neon-synth"


def test_star_delegation_spoke_can_claim_hub_task_and_linear_preserves_order(h: Harness) -> None:
    star_run = RunId("run_star_del")
    plan = plan_start(
        run_id=str(star_run),
        aim="Star task",
        overrides={
            "topology": "star",
            "interaction": "delegation",
            "agents": [
                {"agent_id": "zeta", "harness": "codex", "model": "gpt-6.2-sol"},
                {"agent_id": "alpha", "harness": "opencode", "model": "m1"},
            ],
        },
    )
    h.start_from_plan(star_run, plan)
    ok(
        h.send(
            star_run,
            "zeta",
            "blackboard.post",
            {"topic": "task", "body": "do x", "tags": ["task-x"]},
        )
    )
    ok(h.send(star_run, "alpha", "blackboard.claim", {"item_id": "task-x"}))
    ok(
        h.send(
            star_run, "alpha", "candidate.publish", {"candidate_id": "task-x", "summary": "done x"}
        )
    )
    ok(
        h.send(
            star_run,
            "zeta",
            "candidate.publish",
            {
                "candidate_id": "cand-zeta-synth",
                "parent_candidate_ids": ["task-x"],
                "summary": "final",
            },
        )
    )
    assert h.daemon.bus.state_store.projections(star_run).run_state.outcome == "accepted"

    lin_run = RunId("run_linear_order")
    lin_plan = plan_start(
        run_id=str(lin_run),
        aim="Pipeline",
        overrides={
            "topology": "linear",
            "agents": [
                {"agent_id": "z", "harness": "codex", "model": "gpt-6.2-sol"},
                {"agent_id": "a", "harness": "opencode", "model": "m1"},
            ],
        },
    )
    h.start_from_plan(lin_run, lin_plan)
    g = h.daemon.topology_service.current_graph(lin_run)
    assert g.stages == {"z": 0, "a": 1}
    assert g.can_message("z", "a") is True
    assert g.can_message("a", "z") is False
