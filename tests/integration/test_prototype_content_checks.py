"""M6-T6 integration: `swarm-debate.sh` publish rules as an independent evaluator constraint.

DoD (project.md): a revision missing the `## Open questions` heading, or identical to the previous
revision, is flagged by the evaluator and cannot be the accepted result (ADR 0014).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from swarm_harness.adapters.evaluator_document import DocumentRulesEvaluator, InMemoryDocuments
from swarm_harness.adapters.harness_fake import FakeHarnessDriver
from swarm_harness.adapters.session_fake import FakeSessionAdapter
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
from swarm_harness.core.kernel import ManualClock
from swarm_harness.presets import load_preset

DOC = "project-brief"
PEERS = ("ada", "bo", "di", "ev")
GOOD = "# Brief\n\nScope.\n\n## Open questions\n- Where does hc end?\n"
NO_HEADING = "# Brief\n\nScope.\n\n## Questions\n- Where does hc end?\n"
GOOD_V2 = "# Brief\n\nScope, revised.\n\n## Open questions\n- Where does hc end?\n"


class _Run:
    def __init__(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        self.docs = InMemoryDocuments()
        self.evaluator = DocumentRulesEvaluator(self.docs)
        self.daemon = SwarmDaemon(
            storage=None,
            session_port=FakeSessionAdapter(),
            drivers={h: FakeHarnessDriver(h) for h in ("claude", "codex", "agy", "opencode")},
            clock=ManualClock(),
            evaluators={self.evaluator.evaluator_id: self.evaluator},
        )
        self.run = RunId("run_content_checks")
        self._seq = 0
        preset = load_preset("swarm_debate", workspace=str(ws))
        self.send(
            "albert", "run.create", {"aim": "a", "approval_mode": "autonomous"}, kind=ActorKind.USER
        )
        self.daemon.objective_manager.start_intake(
            self.run, actor=Actor(kind=ActorKind.USER, id="albert"), spawn_agents=False
        )
        self.send("intake-1", "objective.propose", preset["objective"], mode=PrimitiveMode.PROPOSAL)
        reply = self.send(
            "intake-1", "config.propose", preset["config"], mode=PrimitiveMode.PROPOSAL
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

    def publish(self, author: str, revision: int, text: str) -> None:
        ref = self.docs.put(f"drafts/{revision}.md", text)
        params: dict[str, Any] = {
            "candidate_id": DOC,
            "summary": f"Draft {revision}",
            "artifact_ref": ref,
        }
        if revision > 1:
            params["revision"] = revision
        reply = self.send(author, "candidate.publish", params)
        assert reply.status is CommandStatus.ACCEPTED, reply.reason

    def all_approve(self, revision: int) -> None:
        for peer in PEERS:
            self.send(peer, "candidate.approve", {"candidate_id": DOC, "revision": revision})

    def proj(self) -> Any:
        return self.daemon.bus.state_store.projections(self.run)

    def latest_eval(self) -> dict[str, Any]:
        evals = self.proj().evaluation.results
        return dict(evals[sorted(evals, key=lambda k: int(evals[k].get("at_seq", 0)))[-1]])

    def close(self) -> None:
        self.daemon.close()


@pytest.fixture
def run(tmp_path: Path) -> Any:
    r = _Run(tmp_path)
    yield r
    r.close()


@pytest.mark.integration
def test_revision_missing_open_questions_heading_cannot_be_accepted(run: _Run) -> None:
    run.publish("ada", 1, NO_HEADING)
    run.all_approve(1)
    ev = run.latest_eval()
    assert ev["evaluator_id"] == "eval:document_rules"
    assert ev["artifact"]["constraints_satisfied"] == {DOC: False}
    assert any("## Open questions" in i for i in ev["artifact"]["unresolved_issues"])
    proj = run.proj()
    decision = proj.control.latest_decision
    assert decision is not None and decision.accepted is False
    assert "failed or lack an independent evaluation" in decision.rationale
    assert proj.run_state.status == "running"
    assert proj.run_state.selected_candidate_id is None

    # Fixing the document in a new revision lets the same unanimous review complete.
    run.publish("bo", 2, GOOD)
    run.all_approve(2)
    final = run.proj()
    assert final.run_state.status == "terminated"
    assert final.run_state.outcome == "accepted"
    assert final.run_state.selected_candidate_id == DOC
    assert run.latest_eval()["artifact"]["constraints_satisfied"] == {DOC: True}


@pytest.mark.integration
def test_unchanged_revision_is_flagged_and_cannot_be_accepted(run: _Run) -> None:
    run.publish("ada", 1, GOOD)
    run.send("bo", "candidate.object", {"candidate_id": DOC, "revision": 1, "reason": "x"})
    run.publish("bo", 2, GOOD)  # byte-identical to draft 1
    run.all_approve(2)
    ev = run.latest_eval()
    assert ev["artifact"]["constraints_satisfied"] == {DOC: False}
    assert any("unchanged from revision 1" in i for i in ev["artifact"]["unresolved_issues"])
    assert run.proj().run_state.status == "running"
    assert run.proj().control.latest_decision.accepted is False

    run.publish("di", 3, GOOD_V2)
    run.all_approve(3)
    assert run.proj().run_state.outcome == "accepted"


@pytest.mark.integration
def test_missing_document_is_flagged(run: _Run) -> None:
    reply = run.send("ada", "candidate.publish", {"candidate_id": DOC, "summary": "no ref"})
    assert reply.status is CommandStatus.ACCEPTED
    run.all_approve(1)
    ev = run.latest_eval()
    assert ev["artifact"]["constraints_satisfied"] == {DOC: False}
    assert any("document not found" in i for i in ev["artifact"]["unresolved_issues"])
    assert run.proj().run_state.status == "running"
