"""Unit tests for the M6-T1 prototype-parity building blocks (pure, no bus)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from swarmh.adapters.harness_fake import FakeHarnessDriver
from swarmh.core.domain import (
    INTERACTION_CLOCK_TIMER_KIND,
    Actor,
    ActorKind,
    AgentDirective,
    Emit,
    Event,
    EventId,
    HarnessDriverPort,
    HarnessLaunchRequest,
    PhaseId,
    ProposedPrimitive,
    RunId,
    resolve_revision_stances,
)
from swarmh.core.kernel import ReadOnlyPluginContext
from swarmh.plugins.decision import UnanimityDecisionPlugin
from swarmh.plugins.interaction import PeerReviewPlugin
from swarmh.plugins.policy import StaticPhaseScriptPolicy
from swarmh.presets import available_presets, load_preset

RUN = RunId("run_unit_m6")


class _Clock:
    def now(self) -> datetime:
        return datetime(2026, 12, 7, 6, 0, tzinfo=UTC)

    def monotonic(self) -> float:
        return 0.0


def _ctx(state: dict[str, Any]) -> ReadOnlyPluginContext:
    return ReadOnlyPluginContext(
        run_id=RUN, phase_id=PhaseId("phase_1"), clock=_Clock(), state=state
    )


def _ev(event_type: str, payload: dict[str, Any], *, actor: str = "x", seq: int = 1) -> Event:
    return Event(
        event_id=EventId(f"ev_{seq:04d}"),
        run_id=RUN,
        seq=seq,
        type=event_type,
        timestamp="2026-12-07T06:00:00Z",
        actor=Actor(kind=ActorKind.SWARM_AGENT, id=actor),
        payload=payload,
    )


def _cand(
    *,
    rev: int,
    rev_authors: dict[int, str],
    approvals: dict[str, tuple[int, int]],
    objections: tuple[tuple[str, int, int], ...] = (),
) -> dict[str, Any]:
    """approvals: actor -> (revision, at_seq); objections: (actor, revision, at_seq)."""
    return {
        "candidate_id": "doc",
        "author_id": rev_authors[1],
        "current_revision": rev,
        "revisions": [
            {"revision": r, "actor": {"kind": "swarm_agent", "id": a}}
            for r, a in sorted(rev_authors.items())
        ],
        "approvals": {a: {"revision": r, "at_seq": s} for a, (r, s) in approvals.items()},
        "objections": [
            {"actor_id": a, "revision": r, "at_seq": s, "reason": "r"} for a, r, s in objections
        ],
    }


# --- resolve_revision_stances --------------------------------------------------------------


@pytest.mark.unit
def test_latest_stance_wins_per_reviewer_on_current_revision() -> None:
    cand = _cand(
        rev=2,
        rev_authors={1: "ada", 2: "bo"},
        approvals={"ada": (2, 20), "bo": (2, 11), "di": (1, 5), "ev": (2, 9)},
        objections=(("ada", 2, 15), ("bo", 2, 12), ("di", 2, 8), ("ev", 1, 3)),
    )
    st = resolve_revision_stances(cand)
    assert st.revision == 2
    # ada: objected@15 then approved@20 -> approver; bo: approved@11 then objected@12 -> objector
    # di: approved only rev 1, objected rev 2 -> objector; ev: objection on old rev ignored.
    assert st.approvers == frozenset({"ada", "ev"})
    assert st.objectors == frozenset({"bo", "di"})
    assert st.has_unresolved_objections


@pytest.mark.unit
def test_stances_for_explicit_older_revision_and_empty_candidate() -> None:
    cand = _cand(rev=2, rev_authors={1: "ada", 2: "bo"}, approvals={"di": (1, 5)})
    assert resolve_revision_stances(cand, revision=1).approvers == frozenset({"di"})
    empty = resolve_revision_stances({"current_revision": 1})
    assert empty.approvers == frozenset()
    assert not empty.has_unresolved_objections


@pytest.mark.unit
def test_unanimity_counts_resolved_objection_as_approval() -> None:
    plugin = UnanimityDecisionPlugin()
    cand = _cand(
        rev=1,
        rev_authors={1: "ada"},
        approvals={"ada": (1, 4), "bo": (1, 9)},
        objections=(("bo", 1, 6),),
    )
    state = {"active_agents": ["ada", "bo"], "candidates": {"doc": cand}}
    result = plugin._decide(_ctx(state), _ev("decision.requested", {}), {"doc": cand}, {})
    assert result.accepted is True
    assert result.selected_candidate_id == "doc"


# --- peer_review ---------------------------------------------------------------------------


def _review_state(cand: dict[str, Any], roster: dict[str, str] | None = None) -> dict[str, Any]:
    agents = ["ada", "bo", "di"]
    return {
        "active_agents": agents,
        "candidates": {"doc": cand},
        "roster": {a: {"status": (roster or {}).get(a, "idle")} for a in agents},
    }


def _exit_effects(effects: Any) -> list[Emit]:
    return [
        e for e in effects if isinstance(e, Emit) and e.event_type == "phase.exit_condition_met"
    ]


@pytest.mark.unit
def test_peer_review_author_is_current_revision_publisher() -> None:
    plugin = PeerReviewPlugin()
    # rev 2 by bo: non-author peers are ada + di; the original creator ada must count.
    cand = _cand(rev=2, rev_authors={1: "ada", 2: "bo"}, approvals={"di": (2, 5)})
    ctx = _ctx(_review_state(cand))
    plugin.on_activate(ctx, {})
    requests = plugin.on_event(
        ctx, _ev("candidate.published", {"candidate_id": "doc", "revision": 2}, actor="bo")
    )
    assert [e.to for e in requests if isinstance(e, AgentDirective)] == ["ada", "di"]
    assert _exit_effects(plugin.on_event(ctx, _ev("candidate.approved", {}))) == []

    cand = _cand(rev=2, rev_authors={1: "ada", 2: "bo"}, approvals={"di": (2, 5), "ada": (2, 6)})
    exits = _exit_effects(plugin.on_event(_ctx(_review_state(cand)), _ev("candidate.approved", {})))
    assert len(exits) == 1
    assert exits[0].payload["approvers"] == ["ada", "di"]


@pytest.mark.unit
def test_peer_review_count_author_requires_every_active_agent() -> None:
    plugin = PeerReviewPlugin()
    partial = _cand(rev=1, rev_authors={1: "ada"}, approvals={"bo": (1, 2), "di": (1, 3)})
    ctx = _ctx(_review_state(partial))
    requests = plugin.on_activate(ctx, {"candidate_ids": ["doc"], "count_author_approval": True})
    author_requests = [e.text for e in requests if isinstance(e, AgentDirective) and e.to == "ada"]
    assert len(author_requests) == 1
    assert "review revisions you published" in author_requests[0]
    expected_approve = f"swarmh candidate.approve --run {RUN} --candidate-id doc --revision 1"
    assert expected_approve in author_requests[0]
    assert _exit_effects(plugin.on_event(ctx, _ev("candidate.approved", {}))) == []

    full = _cand(
        rev=1, rev_authors={1: "ada"}, approvals={"bo": (1, 2), "di": (1, 3), "ada": (1, 4)}
    )
    exits = _exit_effects(plugin.on_event(_ctx(_review_state(full)), _ev("candidate.approved", {})))
    assert exits[0].payload["approvers"] == ["ada", "bo", "di"]


@pytest.mark.unit
def test_peer_review_fires_once_per_revision_and_rearms_on_rejected_decision() -> None:
    plugin = PeerReviewPlugin()
    cand = _cand(rev=1, rev_authors={1: "ada"}, approvals={"bo": (1, 2), "di": (1, 3)})
    ctx = _ctx(_review_state(cand))
    plugin.on_activate(ctx, {})
    assert len(_exit_effects(plugin.on_event(ctx, _ev("candidate.approved", {})))) == 1
    # Same revision again: no duplicate trigger.
    assert _exit_effects(plugin.on_event(ctx, _ev("candidate.approved", {}))) == []
    # An accepted decision keeps it disarmed; a rejected one re-arms it.
    plugin.on_event(ctx, _ev("decision.completed", {"accepted": True}))
    assert _exit_effects(plugin.on_event(ctx, _ev("candidate.approved", {}))) == []
    plugin.on_event(ctx, _ev("decision.completed", {"accepted": False}))
    assert len(_exit_effects(plugin.on_event(ctx, _ev("candidate.approved", {})))) == 1


@pytest.mark.unit
def test_peer_review_clock_tick_reminds_only_idle_agents_with_configured_text() -> None:
    plugin = PeerReviewPlugin()
    cand = _cand(rev=1, rev_authors={1: "ada"}, approvals={})
    ctx = _ctx(_review_state(cand, roster={"bo": "working", "di": "blocked"}))
    plugin.on_activate(ctx, {"clock_text": "CLOCK: go"})

    effects = plugin.on_event(
        ctx, _ev("deadline.reached", {"timer_id": "t", "kind": INTERACTION_CLOCK_TIMER_KIND})
    )
    assert [(e.to, e.text) for e in effects if isinstance(e, AgentDirective)] == [
        ("ada", "CLOCK: go")
    ]
    # Unrelated timer kinds are ignored.
    assert plugin.on_event(ctx, _ev("deadline.reached", {"timer_id": "t", "kind": "other"})) == ()


# --- static policy -------------------------------------------------------------------------


@pytest.mark.unit
def test_static_policy_rearms_final_step_after_rejected_decision() -> None:
    plugin = StaticPhaseScriptPolicy()
    ctx = _ctx({"status": "running"})
    plugin.on_activate(ctx, {"phases": [{"decision": "unanimity", "decide_on_exit": True}]})

    def names(effects: Any) -> list[str]:
        return [e.primitive.name for e in effects if isinstance(e, ProposedPrimitive)]

    assert names(plugin.on_event(ctx, _ev("phase.exit_condition_met", {}))) == ["decision.request"]
    assert names(plugin.on_event(ctx, _ev("decision.completed", {"accepted": False}))) == []
    # A later exit on the re-armed final step requests a decision again.
    assert names(plugin.on_event(ctx, _ev("phase.exit_condition_met", {}))) == ["decision.request"]
    assert names(plugin.on_event(ctx, _ev("decision.completed", {"accepted": True}))) == [
        "run.terminate"
    ]


# --- fake harness driver -------------------------------------------------------------------


@pytest.mark.unit
def test_fake_harness_driver_implements_port_resolves_aliases_and_tracks_leases() -> None:
    driver = FakeHarnessDriver("agy", default_model="gemini-4-neon-high", version="9.9")
    assert isinstance(driver, HarnessDriverPort)
    assert driver.capability_descriptor().harness == "agy"

    plan = driver.resolve_launch(
        HarnessLaunchRequest(run_id=RUN, agent_id="di", model="default", cwd="/w")
    )
    assert plan.resolved_settings.resolved_model == "gemini-4-neon-high"
    assert plan.resolved_settings.harness_version == "9.9"
    assert plan.spawn_spec.argv[0] == "agy"

    lease = driver.setup_trust(run_id=RUN, agent_id="di", workspace_path="/w")
    other = driver.setup_trust(run_id=RunId("run_other"), agent_id="x", workspace_path="/w")
    report = driver.reconcile_trust(active_run_ids=[RUN])
    assert report.removed_lease_ids == (other.lease_id,)
    driver.teardown_trust(lease)
    assert driver.active_leases == {}


# --- presets -------------------------------------------------------------------------------


@pytest.mark.unit
def test_swarm_debate_preset_matches_prototype_roster_and_injects_workspace() -> None:
    assert "swarm_debate" in available_presets()
    preset = load_preset("swarm_debate", workspace="/tmp/ws")
    cfg = preset["config"]
    assert (cfg["topology"], cfg["interaction"], cfg["decision"], cfg["control_policy"]) == (
        "blackboard",
        "peer_review",
        "unanimity",
        "static",
    )
    roster = {a["agent_id"]: a["harness"] for a in cfg["agents"]}
    assert roster == {"ada": "claude", "bo": "codex", "di": "agy", "ev": "opencode"}
    assert sorted(cfg["decision_config"]["voters"]) == sorted(roster)
    assert all(a["options"]["cwd"] == "/tmp/ws" for a in cfg["agents"])
    # Loads are independent copies.
    assert "options" not in load_preset("swarm_debate")["config"]["agents"][0]
    with pytest.raises(KeyError, match="Unknown preset"):
        load_preset("nope")
