"""Execution-plane StalenessMonitor: liveness vs progress watchdog (M6-T3, ADR 0011).

Inputs are committed events only (substrate status via `agent.state.changed`, agent-authored
shared-state events, heartbeats, usage). Detectors run on a periodic `health_watch` kernel timer
driven by the bus clock. Output is `agent.health.changed` submitted as service principal
`health_monitor`; what to do about it is the control policy's decision (recovery ladder).
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from swarmh.core.domain import (
    ACTIVE_AGENT_STATES,
    Actor,
    ActorKind,
    CommandId,
    CommandReply,
    Envelope,
    EnvelopeId,
    Event,
    EventId,
    PrimitiveMode,
    RunId,
    RunProjectionSet,
    StalenessThresholds,
    parse_agent_state,
    resolve_revision_stances,
)
from swarmh.core.kernel import CommandBus, KernelScheduler, internal_command_ids

HEALTH_WATCH_TIMER_KIND = "health_watch"
_HEALTH_WATCH_TIMER_ID = "health_watch"

# Shared-state events that count as progress when authored by the agent itself.
PROGRESS_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "blackboard.posted",
        "blackboard.claimed",
        "candidate.published",
        "candidate.approved",
        "candidate.objected",
        "hypothesis.added",
        "hypothesis.dismissed",
        "hypothesis.reopened",
        "message.sent",
        "tree.operation.requested",
    }
)
_TERMINAL_SESSION_STATES: frozenset[str] = frozenset({"exited", "lost", "failed"})


@dataclass
class _Track:
    state: str
    liveness_at: float
    progress_at: float
    spawned_at: float = 0.0
    health: str = "healthy"
    tokens_since_progress: int = 0
    markers: deque[str] = field(default_factory=lambda: deque(maxlen=16))
    repeats: int = 0
    last_alert_at: float | None = None
    gone: bool = False
    pending_blocked_at: float | None = None
    pending_blocked_summary: str = ""
    pending_blocked_cause: EventId | None = None


@dataclass
class _RunTrack:
    phase_started_at: float
    phase_exit_met: bool = False
    peer_review_targets: set[str] = field(default_factory=set)
    agents: dict[str, _Track] = field(default_factory=dict)


class StalenessMonitor:
    """Deterministic per-agent watchdog emitting `agent.health.changed` (arch §10.2.2)."""

    def __init__(
        self,
        bus: CommandBus,
        scheduler: KernelScheduler,
        *,
        thresholds: StalenessThresholds | None = None,
    ) -> None:
        self._bus = bus
        self._scheduler = scheduler
        self._thresholds = thresholds or StalenessThresholds()
        self._actor = Actor(kind=ActorKind.SERVICE, id="health_monitor")
        self._runs: dict[RunId, _RunTrack] = {}
        self._lock = threading.Lock()
        self._cmd_seq_by_run: dict[RunId, int] = {}
        self._unsubscribe = scheduler.subscribe(self._on_event)

    @property
    def thresholds(self) -> StalenessThresholds:
        return self._thresholds

    def close(self) -> None:
        self._unsubscribe()

    def tracked_agents(self, run_id: RunId) -> Mapping[str, Mapping[str, Any]]:
        """Diagnostics snapshot of in-memory tracking for `run_id`."""
        run = self._runs.get(run_id)
        if run is None:
            return {}
        return {
            aid: {
                "state": t.state,
                "health": t.health,
                "tokens_since_progress": t.tokens_since_progress,
                "repeats": t.repeats,
            }
            for aid, t in sorted(run.agents.items())
        }

    def restore(self, run_id: RunId) -> bool:
        """Rebuild tracking for a recovered run (M6-T5, ADR 0013).

        Every active agent restarts its liveness/progress windows at "now" (a restart is a fresh
        grace period); last known health is kept so recovery ladders continue, and agents whose
        latest limit has not been handled yet stay owned by the limit ladder.
        """
        proj = self._bus.state_store.projections(run_id)
        if proj.run_state.status in {"terminated", "completed"}:
            return False
        now = self._bus.clock.monotonic()
        limited: set[str] = set()
        phase_exit_met = False
        peer_review_targets: set[str] = set()
        for ev in self._bus.event_log.events(run_id):
            aid = str(ev.payload.get("agent_id", ""))
            if ev.type == "limit.detected":
                limited.add(aid)
            elif ev.type in {"agent.restarted", "pairing.replaced", "agent.killed"}:
                limited.discard(aid)
            elif ev.type == "phase.started":
                phase_exit_met = False
            elif ev.type == "interaction.switched":
                phase_exit_met = False
                peer_review_targets = self._extract_peer_review_targets(ev.payload)
            elif ev.type == "candidate.published" and peer_review_targets:
                cid = str(ev.payload.get("candidate_id", "")).strip()
                if cid:
                    peer_review_targets.add(cid)
            elif ev.type == "phase.exit_condition_met":
                phase_exit_met = True
        run = _RunTrack(
            phase_started_at=now,
            phase_exit_met=phase_exit_met,
            peer_review_targets=peer_review_targets,
        )
        for aid, rec in sorted(proj.roster.agents.items()):
            if parse_agent_state(rec.status) not in ACTIVE_AGENT_STATES:
                continue
            last = proj.health.agents.get(aid, {})
            track = _Track(state=rec.status, liveness_at=now, progress_at=now, spawned_at=now)
            track.health = str(last.get("state", "healthy"))
            if track.health != "healthy":
                track.last_alert_at = now
            track.gone = aid in limited
            run.agents[aid] = track
        self._runs[run_id] = run
        if run.agents:
            self._arm(run_id)
        return bool(run.agents)

    # --- dispatch helpers ------------------------------------------------------------------

    def _next_cmd_ids(self, run_id: RunId, prefix: str) -> tuple[EnvelopeId, CommandId]:
        with self._lock:
            seq = self._cmd_seq_by_run.get(run_id, 0) + 1
            self._cmd_seq_by_run[run_id] = seq
        return internal_command_ids(self._bus, run_id, prefix, seq)

    def _dispatch(
        self,
        run_id: RunId,
        prefix: str,
        primitive: str,
        params: Mapping[str, Any],
        cause: EventId | None,
    ) -> CommandReply:
        env_id, cmd_id = self._next_cmd_ids(run_id, prefix)
        return self._bus.dispatch(
            Envelope(
                envelope_id=env_id,
                command_id=cmd_id,
                run_id=run_id,
                actor=self._actor,
                mode=PrimitiveMode.COMMAND,
                primitive=primitive,
                params=dict(params),
                cause=cause,
            )
        )

    def record_heartbeat(
        self,
        run_id: RunId,
        agent_id: str,
        *,
        session_id: str,
        status: str,
        progress_marker: str | None = None,
    ) -> CommandReply:
        """Record an agent-side tool heartbeat as `agent.heartbeat` (liveness + progress marker)."""
        params: dict[str, Any] = {"agent_id": agent_id, "session_id": session_id, "status": status}
        if progress_marker is not None:
            params["progress_marker"] = progress_marker
        return self._dispatch(run_id, "hb", "agent.heartbeat", params, None)

    def _emit(
        self,
        run_id: RunId,
        agent_id: str,
        track: _Track,
        new_state: str,
        *,
        reason: str,
        detector: str,
        evidence: Mapping[str, Any],
        cause: EventId | None,
    ) -> None:
        previous = track.health
        track.health = new_state
        track.last_alert_at = self._bus.clock.monotonic()
        self._dispatch(
            run_id,
            "health",
            "agent.health.changed",
            {
                "agent_id": agent_id,
                "previous_state": previous,
                "new_state": new_state,
                "reason": reason,
                "detector": detector,
                "evidence": dict(evidence),
            },
            cause,
        )

    # --- event intake ----------------------------------------------------------------------

    def _arm(self, run_id: RunId) -> None:
        active = {t.timer_id for t in self._scheduler.active_timers(run_id)}
        if _HEALTH_WATCH_TIMER_ID in active:
            return
        interval = self._thresholds.watch_interval_s
        self._scheduler.schedule_timer(
            run_id,
            timer_id=_HEALTH_WATCH_TIMER_ID,
            kind=HEALTH_WATCH_TIMER_KIND,
            delay_seconds=interval,
            interval_seconds=interval,
        )

    def _on_event(self, event: Event) -> None:
        run_id = event.run_id
        now = self._bus.clock.monotonic()
        etype = event.type
        payload = event.payload

        if etype == "run.terminated":
            self._runs.pop(run_id, None)
            return
        if etype == "phase.started":
            phase_run = self._runs.setdefault(run_id, _RunTrack(phase_started_at=now))
            phase_run.phase_started_at = now
            phase_run.phase_exit_met = False
            return
        if etype == "interaction.switched":
            if run_id in self._runs:
                self._runs[run_id].phase_exit_met = False
                self._runs[run_id].peer_review_targets = self._extract_peer_review_targets(payload)
            return
        if etype == "agent.spawned":
            spawn_run = self._runs.setdefault(run_id, _RunTrack(phase_started_at=now))
            spawn_run.agents[str(payload["agent_id"])] = _Track(
                state="starting", liveness_at=now, progress_at=now, spawned_at=now
            )
            self._arm(run_id)
            return

        run = self._runs.get(run_id)
        if run is None:
            return

        if etype == "run.resumed":
            run.phase_started_at = now
            for agent_track in run.agents.values():
                if not agent_track.gone:
                    agent_track.liveness_at = now
                    agent_track.progress_at = now
                    agent_track.spawned_at = now
                    agent_track.pending_blocked_at = None
                    agent_track.pending_blocked_summary = ""
                    agent_track.pending_blocked_cause = None
            return
        if etype == "phase.exit_condition_met":
            run.phase_exit_met = True
            return
        if etype in {"approval.granted", "approval.denied", "approval.executed"}:
            for agent_track in run.agents.values():
                if not agent_track.gone and agent_track.state in {"idle", "starting"}:
                    agent_track.liveness_at = now
                    agent_track.progress_at = now
            return

        if etype in {"agent.restarted", "pairing.replaced"}:
            track = run.agents.get(str(payload["agent_id"]))
            if track is not None:
                track.liveness_at = now
                track.progress_at = now
                track.spawned_at = now
                track.tokens_since_progress = 0
                track.repeats = 0
                track.markers.clear()
                track.gone = False
                track.pending_blocked_at = None
                track.pending_blocked_summary = ""
                track.pending_blocked_cause = None
            return
        if etype == "limit.detected":
            # The limit fallback ladder owns this agent until it is restarted or replaced
            # (ADR 0012); do not double-report the dead session as unresponsive.
            track = run.agents.get(str(payload["agent_id"]))
            if track is not None:
                track.gone = True
            return
        if etype == "agent.killed":
            run.agents.pop(str(payload["agent_id"]), None)
            return
        if etype == "agent.state.changed":
            self._on_state(run_id, run, event, now)
            return
        if etype == "internal.signal.recorded":
            self._on_signal(run_id, run, event, now)
            return
        if etype == "agent.usage.recorded":
            self._on_usage(run, payload)
            return
        if etype == "deadline.reached" and payload.get("kind") == HEALTH_WATCH_TIMER_KIND:
            self._evaluate(run_id, run, event, now)
            return
        if etype in PROGRESS_EVENT_TYPES:
            if etype == "candidate.published" and run.peer_review_targets:
                cid = str(payload.get("candidate_id", "")).strip()
                if cid:
                    run.peer_review_targets.add(cid)
            track = run.agents.get(event.actor.id)
            if track is not None:
                self._progress(run_id, event.actor.id, track, now, event.event_id, etype)

    def _progress(
        self,
        run_id: RunId,
        agent_id: str,
        track: _Track,
        now: float,
        cause: EventId | None,
        signal: str,
    ) -> None:
        track.progress_at = now
        track.liveness_at = now
        track.tokens_since_progress = 0
        track.repeats = 0
        if track.health in {"stalled", "unresponsive"}:
            self._emit(
                run_id,
                agent_id,
                track,
                "healthy",
                reason="progress_resumed",
                detector="progress",
                evidence={"signal": signal},
                cause=cause,
            )

    def _on_state(self, run_id: RunId, run: _RunTrack, event: Event, now: float) -> None:
        agent_id = str(event.payload["agent_id"])
        track = run.agents.get(agent_id)
        if track is None:
            return
        state = str(event.payload["state"])
        track.state = state
        track.liveness_at = now
        summary = str(event.payload.get("summary", ""))
        if state == "blocked" and track.health != "blocked":
            proj = self._bus.state_store.projections(run_id)
            raw_staleness = proj.control.control_policy_config.get("staleness")
            th = (
                self._thresholds.with_overrides(raw_staleness)
                if isinstance(raw_staleness, Mapping)
                else self._thresholds
            )
            if (
                summary.lower().startswith("blocked:auth")
                and th.blocked_auth_startup_grace_s > 0
                and (now - track.spawned_at) < th.blocked_auth_startup_grace_s
            ):
                track.pending_blocked_at = now
                track.pending_blocked_summary = summary
                track.pending_blocked_cause = event.event_id
                self._arm(run_id)
                return
            track.pending_blocked_at = None
            track.pending_blocked_summary = ""
            track.pending_blocked_cause = None
            self._emit(
                run_id,
                agent_id,
                track,
                "blocked",
                reason=summary or "session blocked waiting for input",
                detector="blocked",
                evidence={"state": state, "summary": summary},
                cause=event.event_id,
            )
        elif state in {"working", "idle"}:
            track.pending_blocked_at = None
            track.pending_blocked_summary = ""
            track.pending_blocked_cause = None
            if track.health == "blocked":
                self._emit(
                    run_id,
                    agent_id,
                    track,
                    "healthy",
                    reason="unblocked",
                    detector="blocked",
                    evidence={"state": state},
                    cause=event.event_id,
                )
        elif state in _TERMINAL_SESSION_STATES and not track.gone:
            track.gone = True
            detector = "session_lost" if state == "lost" else "session_exited"
            self._emit(
                run_id,
                agent_id,
                track,
                "unresponsive",
                reason=f"{detector}: {summary or state}",
                detector=detector,
                evidence={"state": state, "summary": summary},
                cause=event.event_id,
            )

    def _on_signal(self, run_id: RunId, run: _RunTrack, event: Event, now: float) -> None:
        primitive = event.payload.get("primitive")
        raw = event.payload.get("params")
        params = raw if isinstance(raw, Mapping) else {}
        if primitive == "agent.usage":
            self._on_usage(run, params)
            return
        if primitive != "agent.heartbeat":
            return
        agent_id = str(params.get("agent_id", ""))
        track = run.agents.get(agent_id)
        if track is None:
            return
        track.liveness_at = now
        marker = params.get("progress_marker")
        if marker is None:
            return
        marker = str(marker)
        if track.markers and track.markers[-1] == marker:
            track.repeats += 1
        else:
            if track.markers:
                self._progress(run_id, agent_id, track, now, event.event_id, "heartbeat_marker")
            track.repeats = 0
        track.markers.append(marker)

    def _on_usage(self, run: _RunTrack, params: Mapping[str, Any]) -> None:
        track = run.agents.get(str(params.get("agent_id", "")))
        if track is not None:
            track.tokens_since_progress += int(params.get("input_tokens", 0)) + int(
                params.get("output_tokens", 0)
            )

    # --- detectors -------------------------------------------------------------------------

    @staticmethod
    def _extract_peer_review_targets(payload: Mapping[str, Any]) -> set[str]:
        if payload.get("protocol") != "peer_review":
            return set()
        cfg = payload.get("config")
        if not isinstance(cfg, Mapping):
            return set()
        raw = cfg.get("candidate_ids")
        if not isinstance(raw, (list, tuple)):
            return set()
        return {str(cid) for cid in raw if str(cid).strip()}

    @staticmethod
    def _require_hypothesis(proj: RunProjectionSet) -> bool:
        approved_rev = proj.control.approved_config_revision
        cfg = None
        if approved_rev is not None:
            for rec in proj.control.configs:
                if rec.revision == approved_rev:
                    cfg = rec
                    break
        if cfg is None:
            cfg = proj.control.latest_config
        if cfg is None:
            return True
        return bool(cfg.interaction_config.get("require_hypothesis", True))

    def _is_waiting_for_phase(
        self,
        proj: RunProjectionSet,
        run: _RunTrack,
        agent_id: str,
    ) -> bool:
        """True when an idle agent is legitimately waiting on approvals or phase advancement."""
        if proj.run_state.pending_approvals:
            return True
        if run.phase_exit_met:
            return True
        protocol = proj.run_state.interaction_protocol
        candidates = proj.candidates.candidates
        if protocol == "independent_exploration":
            if not any(rec.author_id == agent_id for rec in candidates.values()):
                return False
            if self._require_hypothesis(proj):
                return any(
                    h.author_id == agent_id and h.status == "open"
                    for h in proj.shared_state.hypotheses.values()
                )
            return True
        if protocol == "peer_review" and candidates:
            target_recs = (
                [candidates[cid] for cid in run.peer_review_targets if cid in candidates]
                if run.peer_review_targets
                else list(candidates.values())
            )
            for rec in target_recs:
                stances = resolve_revision_stances(rec.to_dict())
                if agent_id in stances.approvers and agent_id not in stances.objectors:
                    return True
        if protocol == "synthesis":
            synthesizers: set[str] = set()
            for aid, role in proj.topology.roles.items():
                if role in {"root", "lead", "orchestrator", "hub"}:
                    synthesizers.add(str(aid))
            parents = proj.topology.spec.get("parents")
            if isinstance(parents, Mapping):
                child_ids = {str(k) for k in parents}
                for p in parents.values():
                    if isinstance(p, str) and p.strip() and p not in child_ids:
                        synthesizers.add(p.strip())
            for spec_key in ("root", "hub", "lead"):
                val = proj.topology.spec.get(spec_key)
                if isinstance(val, str) and val.strip():
                    synthesizers.add(val.strip())
            cfg = proj.control.latest_config
            if cfg is not None:
                for key in ("synthesizer", "delegator", "lead"):
                    val = cfg.interaction_config.get(key)
                    if isinstance(val, str) and val.strip():
                        synthesizers.add(val.strip())
                delegate = cfg.decision_config.get("delegate")
                if isinstance(delegate, str) and delegate.strip():
                    synthesizers.add(delegate.strip())
            if synthesizers and agent_id not in synthesizers:
                return True
        return False

    def _evaluate(self, run_id: RunId, run: _RunTrack, event: Event, now: float) -> None:
        proj = self._bus.state_store.projections(run_id)
        if proj.run_state.status in {"paused", "terminated", "aborted"}:
            return
        protocol = proj.run_state.interaction_protocol
        raw_staleness = proj.control.control_policy_config.get("staleness")
        base_th = (
            self._thresholds.with_overrides(raw_staleness)
            if isinstance(raw_staleness, Mapping)
            else self._thresholds
        )
        th = base_th.for_protocol(protocol)
        # Promote any deferred startup blocked:auth that persisted past the grace window
        # (even if still inside the broader phase_grace_s window).
        for agent_id in sorted(run.agents):
            track = run.agents[agent_id]
            if (
                not track.gone
                and track.pending_blocked_at is not None
                and track.state == "blocked"
                and track.health != "blocked"
                and (now - track.spawned_at) >= th.blocked_auth_startup_grace_s
            ):
                pending_summary = track.pending_blocked_summary
                pending_cause = track.pending_blocked_cause or event.event_id
                track.pending_blocked_at = None
                track.pending_blocked_summary = ""
                track.pending_blocked_cause = None
                self._emit(
                    run_id,
                    agent_id,
                    track,
                    "blocked",
                    reason=pending_summary or "session blocked waiting for input",
                    detector="blocked",
                    evidence={"state": track.state, "summary": pending_summary},
                    cause=pending_cause,
                )
        if now - run.phase_started_at < th.phase_grace_s:
            return
        for agent_id in sorted(run.agents):
            track = run.agents[agent_id]
            if track.gone or track.health == "blocked":
                continue
            waiting_idle = track.state in {"idle", "starting"} and self._is_waiting_for_phase(
                proj, run, agent_id
            )
            since_progress = now - track.progress_at
            since_live = now - track.liveness_at
            evidence = {
                "state": track.state,
                "protocol": protocol,
                "since_progress_s": round(since_progress, 3),
                "since_liveness_s": round(since_live, 3),
                "tokens_since_progress": track.tokens_since_progress,
                "repeats": track.repeats,
            }
            verdict: tuple[str, str, float] | None = None
            if not waiting_idle and since_live >= th.no_liveness_s:
                verdict = ("unresponsive", "no_liveness", th.no_liveness_s)
            elif track.repeats + 1 >= th.repeated_output_count and track.repeats > 0:
                verdict = ("stalled", "repeated_output", th.idle_no_progress_s)
            elif track.tokens_since_progress >= th.token_burn_without_progress:
                verdict = ("stalled", "token_burn_no_progress", th.working_no_progress_s)
            elif track.state == "working" and since_progress >= th.working_no_progress_s:
                verdict = ("stalled", "working_no_progress", th.working_no_progress_s)
            elif (
                not waiting_idle
                and track.state in {"idle", "starting"}
                and since_progress >= th.idle_no_progress_s
            ):
                verdict = ("stalled", "idle_no_progress", th.idle_no_progress_s)
            if verdict is None:
                continue
            new_state, detector, window = verdict
            if track.health == new_state:
                last = track.last_alert_at if track.last_alert_at is not None else now
                if now - last < window:
                    continue
                reason = f"still_{new_state}: {detector}"
            else:
                reason = detector
            self._emit(
                run_id,
                agent_id,
                track,
                new_state,
                reason=reason,
                detector=detector,
                evidence=evidence,
                cause=event.event_id,
            )


__all__ = ["HEALTH_WATCH_TIMER_KIND", "PROGRESS_EVENT_TYPES", "StalenessMonitor"]
