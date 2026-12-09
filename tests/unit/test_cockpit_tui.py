"""Cockpit TUI: pure render snapshot, palette, view-model folding (M8-T3)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from swarm_harness.clients.tui import (
    CockpitViewModel,
    PaletteCommand,
    PaletteError,
    complete,
    parse_palette,
    render,
)
from swarm_harness.sdk.surface import load_surface

GOLDEN = Path(__file__).parent / "golden" / "cockpit_frame.txt"

SNAPSHOT: dict[str, Any] = {
    "run_state": {
        "status": "running",
        "approval_mode": "supervised",
        "current_phase_id": "phase_2",
        "interaction_protocol": "peer_review",
        "decision_protocol": "unanimity",
        "locks": ["topology"],
        "aim": "speed up parser",
        "pending_approvals": {
            "cmd_7": {"primitive": "agents.expand", "actor": {"kind": "policy", "id": "rules"}}
        },
    },
    "control": {
        "objectives": {
            "1": {"revision": 1, "statement": "parser >= 2.5x"},
            "2": {"revision": 2, "statement": "parser >= 2.5x, API unchanged"},
        }
    },
    "topology": {"graph": "blackboard"},
    "roster": {
        "agents": {
            "al": {
                "agent_id": "al",
                "harness": "claude",
                "model": "opus",
                "status": "working",
                "health": "healthy",
                "session_id": "s1",
            },
            "bo": {
                "agent_id": "bo",
                "harness": "codex",
                "model": "gpt-5",
                "status": "idle",
                "health": "stale",
                "session_id": "s2",
            },
        }
    },
    "evaluation": {
        "results": {
            "eval_1": {
                "eval_id": "eval_1",
                "category": "artifact",
                "constraints_satisfied": True,
                "score": 0.8,
                "evaluator_id": "tests",
                "recorded_at_seq": 9,
            }
        }
    },
    "budget": {
        "used_total_tokens": 1200,
        "max_tokens": 50000,
        "used_cost_usd": 0.35,
        "max_cost_usd": 5.0,
        "used_turns": 3,
        "max_turns": 40,
    },
}

EVENTS: list[dict[str, Any]] = [
    {
        "seq": 11,
        "type": "primitive.pending_approval",
        "actor": {"kind": "policy", "id": "rules"},
        "payload": {"primitive": "agents.expand", "command_id": "cmd_7"},
    },
    {
        "seq": 12,
        "type": "blackboard.posted",
        "actor": {"kind": "swarm_agent", "id": "al"},
        "payload": {"post_id": "p1", "text": "profiling shows json.loads dominates"},
    },
]


def _vm() -> CockpitViewModel:
    vm = CockpitViewModel(run_id="run_x")
    vm.load_snapshot(SNAPSHOT, 10, attach=True)
    for event in EVENTS:
        vm.apply(event)
    return vm


@pytest.mark.unit
def test_frame_matches_snapshot() -> None:
    frame = "\n".join(render(_vm(), 100, 24)) + "\n"
    if os.environ.get("UPDATE_GOLDEN"):
        GOLDEN.write_text(frame, encoding="utf-8")
    assert frame == GOLDEN.read_text(encoding="utf-8")


@pytest.mark.unit
@pytest.mark.parametrize(("width", "height"), [(40, 10), (80, 30), (160, 50), (10, 3)])
def test_frame_is_exactly_the_terminal_size(width: int, height: int) -> None:
    frame = render(_vm(), width, height, prompt=":topology.reconfigure graph=")
    assert len(frame) == height
    assert all(len(line) == width for line in frame)
    if height > 2:
        assert frame[-1].startswith(":topology.reconfigure"[:width])


@pytest.mark.unit
def test_events_mark_panels_stale_and_duplicates_are_ignored() -> None:
    vm = _vm()
    vm.load_snapshot(SNAPSHOT, 12)
    states = [vm.stale]
    vm.apply(EVENTS[1])  # replayed after a reconnect
    assert [line.seq for line in vm.feed] == [11, 12]
    vm.apply({"seq": 13, "type": "agent.heartbeat", "actor": {}, "payload": {}})
    states.append(vm.stale)  # feed-only event
    vm.apply(
        {
            "seq": 14,
            "type": "deadline.reached",
            "actor": {"kind": "service", "id": "scheduler"},
            "payload": {"kind": "health_watch", "timer_id": "health_watch"},
        }
    )
    states.append(vm.stale)  # watchdog tick hidden from feed and does not mark panels stale
    assert all(line.seq != 14 for line in vm.feed)
    vm.apply({"seq": 15, "type": "topology.reconfigured", "actor": {}, "payload": {}})
    states.append(vm.stale)
    assert states == [False, False, False, True]
    assert vm.last_seq == 15


@pytest.mark.unit
def test_mid_stream_refresh_does_not_skip_feed_lines() -> None:
    vm = _vm()
    vm.load_snapshot(SNAPSHOT, 20)  # a refresh that is ahead of the stream
    vm.apply({"seq": 13, "type": "x.y", "actor": {}, "payload": {}})
    assert vm.feed[-1].seq == 13


@pytest.mark.unit
def test_palette_parses_registry_primitives_and_shortcuts() -> None:
    surface = load_surface()
    assert parse_palette("topology.reconfigure graph=mesh", surface) == PaletteCommand(
        "topology.reconfigure", {"graph": "mesh"}
    )
    assert parse_palette("propose interaction.switch protocol=deliberation", surface) == (
        PaletteCommand("interaction.switch", {"protocol": "deliberation"}, "proposal")
    )
    assert parse_palette("budget.set max_tokens=900 max_cost_usd=1.5", surface).params == {
        "max_tokens": 900,
        "max_cost_usd": 1.5,
    }
    assert parse_palette("approve", surface, pending=["cmd_7", "cmd_9"]) == PaletteCommand(
        "approval.grant", {"command_id": "cmd_7"}
    )
    assert parse_palette("deny cmd_9 too risky", surface, pending=["cmd_7", "cmd_9"]) == (
        PaletteCommand("approval.deny", {"command_id": "cmd_9", "reason": "too risky"})
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "line",
    [
        "",
        "no.such thing=1",
        "topology.reconfigure",
        "topology.reconfigure colour=red",
        "budget.set max_tokens=lots",
        "approve",
        "deny cmd_1",
    ],
)
def test_palette_rejects_bad_input_locally(line: str) -> None:
    with pytest.raises(PaletteError):
        parse_palette(line, load_surface())


@pytest.mark.unit
def test_palette_completion_comes_from_the_registry() -> None:
    surface = load_surface()
    assert complete("topo", surface) == ["topology.reconfigure", "topology.show"]
    assert "deadline.reached" not in complete("", surface)  # internal primitives are not offered


@pytest.mark.unit
def test_cockpit_shows_control_policy_shared_counts_and_manual_hint() -> None:
    manual_snap = {
        **SNAPSHOT,
        "run_state": {**SNAPSHOT["run_state"], "pending_approvals": {}},
        "control": {**SNAPSHOT["control"], "control_policy": None},
        "shared_state": {
            "posts": [{"post_id": "p1"}, {"post_id": "p2"}],
            "hypotheses": {"h1": {"hypothesis_id": "h1"}},
        },
        "candidates": {"candidates": {"c1": {"candidate_id": "c1"}}},
    }
    vm = CockpitViewModel(run_id="run_manual")
    vm.load_snapshot(manual_snap, 10, attach=True)
    rendered = "\n".join(render(vm, 110, 24))
    assert "posts=2  hypotheses=1  candidates=1  policy=manual" in rendered
    assert "APPROVALS (0)  policy=manual" in rendered
    assert "(none pending — manual control)" in rendered

    policy_snap = {
        **manual_snap,
        "control": {**SNAPSHOT["control"], "control_policy": "rule_table"},
    }
    vm2 = CockpitViewModel(run_id="run_pol")
    vm2.load_snapshot(policy_snap, 10, attach=True)
    rendered2 = "\n".join(render(vm2, 110, 24))
    assert "policy=rule_table" in rendered2
    assert "(none pending)" in rendered2
    assert "manual control" not in rendered2
