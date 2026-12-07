"""M6-T1 architecture acceptance test: `swarm-debate.sh` reproduced as a run config (arch §17.3).

The prototype runs four peer editors (ada/bo/di/ev on claude/codex/agy/opencode) over a shared
blackboard. Drafts are published as revisions against the current base, peers object or sign off
on the *current* revision only, the supervisor sends periodic CLOCK reminders, and the run
completes only when all four peers approve the same current revision.

Here the same workflow is the committed `swarm_debate` preset: blackboard topology + peer_review
interaction (author sign-off counts, CLOCK timer) + unanimity decision over the four named
voters + a static single-phase policy, all driven through primitives on fakes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from swarm_harness.adapters.evaluator_document import DocumentRulesEvaluator, InMemoryDocuments
from swarm_harness.adapters.harness_fake import FakeHarnessDriver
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
    FinalRunReport,
    PrimitiveMode,
    RunId,
)
from swarm_harness.core.kernel import ManualClock, ReplayEngine
from swarm_harness.presets import load_preset

DOC = "project-brief"
DRAFT_1 = "# Project brief\n\nScope: planes.\n\n## Open questions\n- Where does hc end?\n"
DRAFT_2 = (
    "# Project brief\n\nScope: planes.\n\n## Open questions\n### Runtime\n- Where does hc end?\n"
)


def _documents() -> tuple[InMemoryDocuments, dict[str, DocumentRulesEvaluator]]:
    """`bb publish` stores drafts/N.md; here the same refs resolve through a fake store."""
    docs = InMemoryDocuments({"drafts/1.md": DRAFT_1, "drafts/2.md": DRAFT_2})
    evaluator = DocumentRulesEvaluator(docs)
    return docs, {evaluator.evaluator_id: evaluator}


PEERS = ("ada", "bo", "di", "ev")


class _Driver:
    """Tiny scripted client: one monotonically numbered envelope per primitive."""

    def __init__(self, daemon: SwarmDaemon, run_id: RunId) -> None:
        self._daemon = daemon
        self._run_id = run_id
        self._seq = 0

    def __call__(
        self,
        actor_id: str,
        primitive: str,
        params: dict[str, Any],
        *,
        kind: ActorKind = ActorKind.SWARM_AGENT,
        mode: PrimitiveMode = PrimitiveMode.COMMAND,
    ) -> CommandReply:
        self._seq += 1
        token = f"{self._run_id}_{self._seq:04d}"
        return self._daemon.bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId(f"env_{token}"),
                command_id=CommandId(f"cmd_{token}"),
                run_id=self._run_id,
                actor=Actor(kind=kind, id=actor_id),
                mode=mode,
                primitive=primitive,
                params=params,
            )
        )


def _clock_sends(storage: SqliteStorageAdapter, run_id: RunId) -> list[str]:
    return sorted(
        str(ev.payload.get("agent_id"))
        for ev in storage.load_events(run_id)
        if ev.type == "agent.directive.sent" and str(ev.payload.get("text", "")).startswith("CLOCK")
    )


def _run_prototype_session(root: Path) -> dict[str, Any]:
    workspace = root / "workspace"
    workspace.mkdir(parents=True)
    preset = load_preset("swarm_debate", workspace=str(workspace))
    cfg = preset["config"]

    drivers = {
        h: FakeHarnessDriver(h, default_model=m)
        for h, m in (
            ("claude", "claude-opus-5-5"),
            ("codex", "gpt-6.2-sol"),
            ("agy", "gemini-4-neon-high"),
            ("opencode", "openrouter/~deepseek/deepseek-flash-latest"),
        )
    }
    storage = SqliteStorageAdapter(root / "runs")
    sessions = FakeSessionAdapter()
    clock = ManualClock()
    daemon = SwarmDaemon(
        storage=storage,
        session_port=sessions,
        drivers=drivers,
        clock=clock,
        evaluators=_documents()[1],
    )
    run_id = RunId("run_swarm_debate")
    send = _Driver(daemon, run_id)
    bus = daemon.bus
    try:
        # --- Setup: the preset is materialized purely through primitives -------------------
        assert (
            send(
                "albert",
                "run.create",
                {"aim": preset["aim"], "approval_mode": preset["approval_mode"]},
                kind=ActorKind.USER,
            ).status
            is CommandStatus.ACCEPTED
        )
        daemon.objective_manager.start_intake(
            run_id, actor=Actor(kind=ActorKind.USER, id="albert"), spawn_agents=False
        )
        send("intake-1", "objective.propose", preset["objective"], mode=PrimitiveMode.PROPOSAL)
        proposed = send("intake-1", "config.propose", cfg, mode=PrimitiveMode.PROPOSAL)
        assert proposed.status is CommandStatus.ACCEPTED, proposed.reason

        proj = bus.state_store.projections(run_id)
        assert proj.run_state.status == "running"
        assert proj.topology.graph == "blackboard"
        assert proj.run_state.interaction_protocol == "peer_review"
        assert proj.run_state.decision_protocol == "unanimity"
        assert sorted(proj.roster.agents) == list(PEERS)
        assert {rec.harness for rec in proj.roster.agents.values()} == set(drivers)
        assert len(sessions.list_sessions(run_id=run_id)) == 4
        assert daemon.interaction_engine.active_plugin(run_id) is not None
        assert daemon.scheduler.active_timers(run_id), "CLOCK timer must be armed"

        # --- Round 1: findings, first draft, a stale-base publish, review ------------------
        send("bo", "blackboard.post", {"topic": "finding", "body": "Notes overlap on planes"})
        send("di", "blackboard.post", {"topic": "question", "body": "Where does hc end?"})
        r1 = send(
            "ada",
            "candidate.publish",
            {"candidate_id": DOC, "summary": "Draft 1", "artifact_ref": "drafts/1.md"},
        )
        assert r1.status is CommandStatus.ACCEPTED
        assert r1.result["revision"] == 1

        # `bb publish 0` after draft 1 exists -> "Draft 1 is current" (stale base rejected).
        stale = send(
            "ev",
            "candidate.publish",
            {"candidate_id": DOC, "summary": "Racing draft", "revision": 1},
        )
        assert stale.status is CommandStatus.REJECTED
        assert stale.error_code == "invalid_candidate_revision"

        for peer in ("ada", "di", "ev"):
            send(peer, "candidate.approve", {"candidate_id": DOC, "revision": 1, "note": "ok"})
        send(
            "bo",
            "candidate.object",
            {"candidate_id": DOC, "revision": 1, "reason": "Open questions not grouped"},
        )
        # Three sign-offs + one objection on the current revision: no decision yet.
        assert bus.state_store.projections(run_id).run_state.status == "running"
        assert bus.state_store.projections(run_id).control.latest_decision is None

        # --- CLOCK: scheduler tick -> interaction directives to every idle peer --------------
        clock.advance(float(cfg["interaction_config"]["clock_interval_seconds"]))
        daemon.scheduler.tick()
        assert _clock_sends(storage, run_id) == sorted(PEERS)

        # --- Round 2: bo publishes the revision based on draft 1 -----------------------------
        r2 = send(
            "bo",
            "candidate.publish",
            {
                "candidate_id": DOC,
                "summary": "Draft 2 (grouped questions)",
                "revision": 2,
                "artifact_ref": "drafts/2.md",
            },
        )
        assert r2.status is CommandStatus.ACCEPTED
        # Approvals of draft 1 no longer count: a revision requires fresh approval from all.
        send("ada", "candidate.object", {"candidate_id": DOC, "revision": 2, "reason": "typo"})
        for peer in ("di", "ev"):
            send(peer, "candidate.approve", {"candidate_id": DOC, "revision": 2})
        # ada's later sign-off resolves ada's own objection (latest stance wins, like `bb`).
        send("ada", "candidate.approve", {"candidate_id": DOC, "revision": 2, "note": "fixed"})
        # Every non-author peer approved, but the author has not: the prototype keeps waiting.
        assert bus.state_store.projections(run_id).run_state.status == "running"
        assert bus.state_store.projections(run_id).control.latest_decision is None

        # The author signs off last -> all four approve the same current revision -> completion.
        send("bo", "candidate.approve", {"candidate_id": DOC, "revision": 2})

        final = bus.state_store.projections(run_id)
        assert final.run_state.status == "terminated"
        assert final.run_state.outcome == "accepted"
        assert final.run_state.selected_candidate_id == DOC
        decision = final.control.latest_decision
        assert decision is not None
        assert decision.accepted is True
        assert decision.protocol == "unanimity"
        assert len(final.control.decisions) == 1, "exactly one (accepted) decision, no retries"
        doc = final.candidates.candidates[DOC]
        assert doc.current_revision == 2
        assert sorted(a for a, info in doc.approvals.items() if info["revision"] == 2) == list(
            PEERS
        )

        # Supervisor cleanup parity: sessions killed, trust released, CLOCK disarmed.
        assert sessions.list_sessions(run_id=run_id) == ()
        assert all(not d.active_leases for d in drivers.values())
        assert daemon.scheduler.active_timers(run_id) == ()

        assert final.control.final_report is not None
        report = FinalRunReport.from_dict(final.control.final_report)
        assert report.outcome == "accepted"
        assert report.selected_candidate_id == DOC

        # Deterministic replay of the whole run from the event log.
        live_json = json.dumps(final.to_dict(), sort_keys=True)
        storage.delete_projections(run_id)
        replayed = ReplayEngine(storage).replay(run_id, after_seq=0)
        assert json.dumps(replayed.projections.to_dict(), sort_keys=True) == live_json

        return {
            "event_types": [ev.type for ev in storage.load_events(run_id)],
            "decision": decision.to_dict(),
            "report": report.to_dict(),
        }
    finally:
        daemon.close()
        storage.close()


@pytest.mark.integration
def test_swarm_debate_preset_reproduces_prototype_unanimous_current_revision_outcome(
    tmp_path: Path,
) -> None:
    first = _run_prototype_session(tmp_path / "a")
    second = _run_prototype_session(tmp_path / "b")
    assert first == second


@pytest.mark.integration
def test_swarm_debate_preset_blocks_completion_until_every_named_peer_approves(
    tmp_path: Path,
) -> None:
    """Three of four sign-offs on the current revision never complete the run."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    preset = load_preset("swarm_debate", workspace=str(workspace))
    drivers = {h: FakeHarnessDriver(h) for h in ("claude", "codex", "agy", "opencode")}
    daemon = SwarmDaemon(
        storage=(storage := SqliteStorageAdapter(tmp_path / "runs")),
        session_port=FakeSessionAdapter(),
        drivers=drivers,
        clock=ManualClock(),
        evaluators=_documents()[1],
    )
    run_id = RunId("run_swarm_debate_partial")
    send = _Driver(daemon, run_id)
    try:
        send(
            "albert",
            "run.create",
            {"aim": preset["aim"], "approval_mode": "autonomous"},
            kind=ActorKind.USER,
        )
        daemon.objective_manager.start_intake(
            run_id, actor=Actor(kind=ActorKind.USER, id="albert"), spawn_agents=False
        )
        send("intake-1", "objective.propose", preset["objective"], mode=PrimitiveMode.PROPOSAL)
        send("intake-1", "config.propose", preset["config"], mode=PrimitiveMode.PROPOSAL)

        send("di", "candidate.publish", {"candidate_id": DOC, "summary": "Draft 1"})
        for peer in ("ada", "bo", "di"):
            send(peer, "candidate.approve", {"candidate_id": DOC, "revision": 1})
        # ev approved an older revision only: does not count for the current one.
        send("ev", "candidate.publish", {"candidate_id": DOC, "summary": "Draft 2"})
        send("ev", "candidate.approve", {"candidate_id": DOC, "revision": 1})

        proj = daemon.bus.state_store.projections(run_id)
        assert proj.run_state.status == "running"
        assert proj.control.latest_decision is None
    finally:
        daemon.close()
        storage.close()
