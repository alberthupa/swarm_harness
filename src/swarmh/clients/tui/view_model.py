"""Cockpit view model: a disposable local view, never an authority (M8-T3, arch §14).

The panels show the daemon's projections as of the last snapshot; the event feed shows the
stream. Events only *mark* the panels stale; the controller re-fetches one snapshot per render
frame however many events arrived (coalescing). After a reconnect the view is rebuilt from a
fresh snapshot and the stream resumes from `last_seq`, so nothing the client holds is ever the
source of truth: deleting the view model loses nothing.
"""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

FEED_LIMIT = 200

# Events that never change what the panels show (the feed still lists them).
_FEED_ONLY_EVENTS = frozenset({"agent.heartbeat", "internal.signal.recorded"})


@dataclass(frozen=True, slots=True)
class FeedLine:
    seq: int
    type: str
    actor: str
    summary: str


def summarize_event(event: Mapping[str, Any]) -> FeedLine:
    payload = dict(event.get("payload") or {})
    etype = str(event.get("type"))
    if etype == "primitive.rejected":
        summary = f"{payload.get('primitive')} rejected [{payload.get('error_code')}]"
    elif etype == "primitive.pending_approval":
        summary = f"{payload.get('primitive')} awaits approval ({payload.get('command_id')})"
    elif etype in {"approval.granted", "approval.denied", "approval.executed"}:
        summary = f"{payload.get('primitive')} {payload.get('command_id')}"
        if payload.get("auto"):
            summary += " (auto)"
        if etype == "approval.executed":
            summary += f" -> {payload.get('status')}"
    else:
        text = json.dumps(payload, sort_keys=True, default=str)
        summary = text if len(text) <= 160 else text[:157] + "..."
    actor = event.get("actor") or {}
    return FeedLine(
        seq=int(event.get("seq", 0)),
        type=etype,
        actor=f"{actor.get('kind')}:{actor.get('id')}",
        summary=summary,
    )


@dataclass
class CockpitViewModel:
    """What the cockpit draws. Built from `snapshot` + streamed events; rebuildable at will."""

    run_id: str
    projections: dict[str, Any] = field(default_factory=dict)
    snapshot_seq: int = 0
    last_seq: int = 0
    feed: deque[FeedLine] = field(default_factory=lambda: deque(maxlen=FEED_LIMIT))
    stale: bool = False
    connected: bool = True
    message: str = ""
    selected_agent: int = 0
    # Replay scrubber (M9-T5): while set, the panels show the run as of this seq, folded by
    # swarmhd from the log (`run.replay`); the feed and the cursor keep following the live run.
    scrub_seq: int | None = None
    scrub_event: dict[str, Any] | None = None

    def load_snapshot(
        self, projections: Mapping[str, Any], snapshot_seq: int, *, attach: bool = False
    ) -> None:
        """Replace the panels' data. `attach=True` (fresh attach) also starts the feed cursor
        at the snapshot; a mid-stream refresh leaves the cursor to the event stream."""
        self.projections = json.loads(json.dumps(projections))
        self.snapshot_seq = snapshot_seq
        if attach:
            self.last_seq = snapshot_seq
        self.stale = self.last_seq > snapshot_seq

    def load_frame(self, frame: Mapping[str, Any]) -> None:
        """Show a replay frame in the panels (the live cursor is left alone)."""
        self.projections = json.loads(json.dumps(frame["projections"]))
        self.scrub_seq = int(frame["at_seq"])
        event = frame.get("event")
        self.scrub_event = dict(event) if isinstance(event, Mapping) else None

    def leave_scrub(self) -> None:
        self.scrub_seq = None
        self.scrub_event = None
        self.stale = True

    def apply(self, event: Mapping[str, Any]) -> None:
        seq = int(event.get("seq", 0))
        if seq <= self.last_seq:
            return  # the stream is gap-free and ordered: anything older is already shown
        self.last_seq = max(self.last_seq, seq)
        payload = event.get("payload")
        if (
            event.get("type") == "deadline.reached"
            and isinstance(payload, Mapping)
            and payload.get("kind") == "health_watch"
        ):
            return
        self.feed.append(summarize_event(event))
        if event.get("type") not in _FEED_ONLY_EVENTS:
            self.stale = True

    # -- read helpers for the renderer --------------------------------------------------------

    def _p(self, name: str) -> dict[str, Any]:
        value = self.projections.get(name)
        return value if isinstance(value, dict) else {}

    @property
    def run_state(self) -> dict[str, Any]:
        return self._p("run_state")

    def objective(self) -> dict[str, Any]:
        objectives = self._p("control").get("objectives") or {}
        if not isinstance(objectives, dict) or not objectives:
            return {"statement": self.run_state.get("aim") or "", "revision": 0}
        key = max(objectives, key=lambda k: int(objectives[k].get("revision", 0) or 0))
        return dict(objectives[key])

    def agents(self) -> list[dict[str, Any]]:
        agents = self._p("roster").get("agents") or {}
        return [dict(agents[k]) for k in sorted(agents)] if isinstance(agents, dict) else []

    def selected(self) -> dict[str, Any] | None:
        agents = self.agents()
        if not agents:
            return None
        return agents[self.selected_agent % len(agents)]

    def pending_approvals(self) -> list[tuple[str, dict[str, Any]]]:
        pending = self.run_state.get("pending_approvals") or {}
        return sorted((str(k), dict(v)) for k, v in pending.items())

    def evaluations(self) -> list[dict[str, Any]]:
        results = self._p("evaluation").get("results") or {}
        if not isinstance(results, dict):
            return []
        return sorted(
            (dict(v) for v in results.values()), key=lambda r: int(r.get("recorded_at_seq", 0))
        )

    def budget(self) -> dict[str, Any]:
        return self._p("budget")

    def control_policy(self) -> str | None:
        raw = self._p("control").get("control_policy")
        return str(raw) if raw else None

    def shared_counts(self) -> dict[str, int]:
        shared = self._p("shared_state")
        posts = shared.get("posts")
        hypotheses = shared.get("hypotheses")
        cands = self._p("candidates").get("candidates")
        return {
            "posts": len(posts) if isinstance(posts, (list, dict)) else 0,
            "hypotheses": len(hypotheses) if isinstance(hypotheses, (list, dict)) else 0,
            "candidates": len(cands) if isinstance(cands, dict) else 0,
        }

    def phase(self) -> dict[str, Any]:
        rs = self.run_state
        return {
            "phase_id": rs.get("current_phase_id"),
            "topology": self._p("topology").get("graph"),
            "interaction": rs.get("interaction_protocol"),
            "decision": rs.get("decision_protocol"),
            "policy": self.control_policy(),
            "locks": rs.get("locks") or [],
        }


__all__ = ["FEED_LIMIT", "CockpitViewModel", "FeedLine", "summarize_event"]
