"""Pure domain contracts for agent sessions, capability descriptors, and resolved launch settings.

Implements arch_summary.md §10.6 (hc session-port contract), §10.7 (capability descriptor),
and §10.8 (harness driver launch/trust contracts). Pure stdlib only; no tech dependencies.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from swarmh.core.domain.ids import RunId
from swarmh.core.domain.surface import AgentSurface

LABEL_SWARM_RUN = "swarm_run"
LABEL_SWARM_AGENT = "swarm_agent"
LABEL_SWARM_HARNESS = "swarmh"


def _freeze_mapping(data: Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(data, MappingProxyType):
        return data
    return MappingProxyType(copy.deepcopy(dict(data)))


def _freeze_str_mapping(data: Mapping[str, str]) -> Mapping[str, str]:
    if isinstance(data, MappingProxyType):
        return data
    return MappingProxyType({str(k): str(v) for k, v in sorted(data.items())})


def _freeze_options_mapping(
    data: Mapping[str, tuple[str, ...] | list[str]],
) -> Mapping[str, tuple[str, ...]]:
    return MappingProxyType({str(k): tuple(str(x) for x in v) for k, v in sorted(data.items())})


class SessionState(StrEnum):
    """Normalized agent session lifecycle and native status states (arch §10.1, §10.6)."""

    CREATED = "created"
    STARTING = "starting"
    IDLE = "idle"
    WORKING = "working"
    DONE = "done"
    BLOCKED = "blocked"
    ERROR = "error"
    EXITED = "exited"
    LOST = "lost"
    REMOVED = "removed"

    def is_ready_for_turn_send(self) -> bool:
        """Return True when the session can accept a turn-gated message immediately."""
        return self in {SessionState.IDLE, SessionState.DONE}

    def is_terminal(self) -> bool:
        """Return True when the underlying session process is no longer live."""
        return self in {SessionState.EXITED, SessionState.LOST, SessionState.REMOVED}


class SessionEventKind(StrEnum):
    """Ordered push-telemetry event types emitted by SessionPort.subscribe (arch §10.6)."""

    SNAPSHOT = "snapshot"
    CREATED = "created"
    STATUS = "status"
    TURN = "turn"
    LOST = "lost"
    RESTARTED = "restarted"
    FINISHED = "finished"
    REMOVED = "removed"
    HEARTBEAT = "heartbeat"
    LIMIT = "limit"


class LimitKind(StrEnum):
    """Classified provider/harness execution limits (arch §10.7, §11.1.1)."""

    RATE_LIMIT = "rate_limit"
    QUOTA_EXHAUSTED = "quota_exhausted"
    CONTEXT_WINDOW_EXCEEDED = "context_window_exceeded"
    MODEL_UNAVAILABLE = "model_unavailable"
    TRANSIENT_ERROR = "transient_error"


class CwdRebindStrategy(StrEnum):
    """How a harness handles switching the underlying git worktree (arch §10.5, §10.7)."""

    SYMLINK_LIVE = "symlink_live"
    RESPAWN_WITH_HANDOFF = "respawn_with_handoff"


class PermissionChangeSupport(StrEnum):
    """Whether a harness absorbs permission profile changes mid-run (arch §10.7, §10.9)."""

    LIVE = "live"
    REQUIRES_RESTART = "requires_restart"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True, slots=True)
class CapabilitySupports:
    """Feature-support flags published by a harness driver (arch §10.7)."""

    deliver_message_midrun: bool = True
    idle_detection: str = "hc_status"
    token_usage: str = "none"
    cost_reporting: bool = False
    permission_change_midrun: PermissionChangeSupport = PermissionChangeSupport.REQUIRES_RESTART
    mcp_tools: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "deliver_message_midrun": self.deliver_message_midrun,
            "idle_detection": self.idle_detection,
            "token_usage": self.token_usage,
            "cost_reporting": self.cost_reporting,
            "permission_change_midrun": self.permission_change_midrun.value,
            "mcp_tools": self.mcp_tools,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CapabilitySupports:
        return cls(
            deliver_message_midrun=bool(data.get("deliver_message_midrun", True)),
            idle_detection=str(data.get("idle_detection", "hc_status")),
            token_usage=str(data.get("token_usage", "none")),
            cost_reporting=bool(data.get("cost_reporting", False)),
            permission_change_midrun=PermissionChangeSupport(
                str(
                    data.get(
                        "permission_change_midrun",
                        PermissionChangeSupport.REQUIRES_RESTART.value,
                    )
                )
            ),
            mcp_tools=bool(data.get("mcp_tools", False)),
        )


@dataclass(frozen=True, slots=True)
class HealthCapabilities:
    """Preflight and runtime health-monitoring capabilities of a harness (arch §10.7)."""

    preflight_probe: bool = True
    probe_timeout_s: int = 90
    heartbeat: str = "status_events"
    staleness_detection: tuple[str, ...] = ("idle", "no_progress")

    def __post_init__(self) -> None:
        if self.probe_timeout_s <= 0:
            msg = f"probe_timeout_s must be positive, got {self.probe_timeout_s}"
            raise ValueError(msg)
        object.__setattr__(
            self,
            "staleness_detection",
            tuple(str(x) for x in self.staleness_detection),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "preflight_probe": self.preflight_probe,
            "probe_timeout_s": self.probe_timeout_s,
            "heartbeat": self.heartbeat,
            "staleness_detection": list(self.staleness_detection),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HealthCapabilities:
        return cls(
            preflight_probe=bool(data.get("preflight_probe", True)),
            probe_timeout_s=int(data.get("probe_timeout_s", 90)),
            heartbeat=str(data.get("heartbeat", "status_events")),
            staleness_detection=tuple(
                str(x) for x in data.get("staleness_detection", ("idle", "no_progress"))
            ),
        )


@dataclass(frozen=True, slots=True)
class LimitCapabilities:
    """Provider/harness limit detection and fallback capabilities (arch §10.7, §11.1.1)."""

    detects: tuple[LimitKind, ...] = ()
    fallbacks: tuple[str, ...] = ()
    retry_hint: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "detects",
            tuple(x if isinstance(x, LimitKind) else LimitKind(str(x)) for x in self.detects),
        )
        object.__setattr__(self, "fallbacks", tuple(str(x) for x in self.fallbacks))

    def to_dict(self) -> dict[str, Any]:
        return {
            "detects": [d.value for d in self.detects],
            "fallbacks": list(self.fallbacks),
            "retry_hint": self.retry_hint,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LimitCapabilities:
        return cls(
            detects=tuple(LimitKind(str(x)) for x in data.get("detects", ())),
            fallbacks=tuple(str(x) for x in data.get("fallbacks", ())),
            retry_hint=bool(data.get("retry_hint", False)),
        )


@dataclass(frozen=True, slots=True)
class HarnessCapabilityDescriptor:
    """Adapter-owned capability descriptor published per harness driver (arch §10.7)."""

    harness: str
    harness_version: str = "unknown"
    provider: str = "unknown"
    models: tuple[str, ...] = ()
    default_model: str | None = None
    options: Mapping[str, tuple[str, ...]] = field(default_factory=lambda: MappingProxyType({}))
    supports: CapabilitySupports = field(default_factory=CapabilitySupports)
    health: HealthCapabilities = field(default_factory=HealthCapabilities)
    limits: LimitCapabilities = field(default_factory=LimitCapabilities)
    cwd_rebind_strategy: CwdRebindStrategy = CwdRebindStrategy.SYMLINK_LIVE

    def __post_init__(self) -> None:
        if not self.harness:
            msg = "harness must be non-empty"
            raise ValueError(msg)
        object.__setattr__(self, "models", tuple(str(m) for m in self.models))
        object.__setattr__(self, "options", _freeze_options_mapping(self.options))

    def supports_effort(self, effort: str) -> bool:
        allowed = self.options.get("effort", ())
        return effort in allowed

    def to_dict(self) -> dict[str, Any]:
        return {
            "harness": self.harness,
            "harness_version": self.harness_version,
            "provider": self.provider,
            "models": list(self.models),
            "default_model": self.default_model,
            "options": {k: list(v) for k, v in sorted(self.options.items())},
            "supports": self.supports.to_dict(),
            "health": self.health.to_dict(),
            "limits": self.limits.to_dict(),
            "cwd_rebind_strategy": self.cwd_rebind_strategy.value,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HarnessCapabilityDescriptor:
        raw_options = dict(data.get("options", {}))
        return cls(
            harness=str(data["harness"]),
            harness_version=str(data.get("harness_version", "unknown")),
            provider=str(data.get("provider", "unknown")),
            models=tuple(str(m) for m in data.get("models", ())),
            default_model=(
                str(data["default_model"]) if data.get("default_model") is not None else None
            ),
            options={str(k): tuple(str(x) for x in v) for k, v in raw_options.items()},
            supports=CapabilitySupports.from_dict(data.get("supports", {})),
            health=HealthCapabilities.from_dict(data.get("health", {})),
            limits=LimitCapabilities.from_dict(data.get("limits", {})),
            cwd_rebind_strategy=CwdRebindStrategy(
                str(data.get("cwd_rebind_strategy", CwdRebindStrategy.SYMLINK_LIVE.value))
            ),
        )


@dataclass(frozen=True, slots=True)
class ResolvedLaunchSettings:
    """Exact resolved settings used to launch an agent session, persisted for comparison (M3-T4).

    Distinguishes requested values (aliases / defaults) from the concrete resolved
    model, effort, permission profile, flags, argv, and harness version actually used.
    """

    harness: str
    harness_version: str
    provider: str
    requested_model: str
    resolved_model: str
    requested_effort: str | None = None
    resolved_effort: str | None = None
    permission_profile: str = "default"
    argv: tuple[str, ...] = ()
    flags: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    env_keys: tuple[str, ...] = ()
    cwd: str | None = None
    mcp_enabled: bool = False
    cwd_rebind_strategy: CwdRebindStrategy = CwdRebindStrategy.SYMLINK_LIVE
    harness_specific: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "argv", tuple(str(a) for a in self.argv))
        object.__setattr__(self, "flags", _freeze_mapping(self.flags))
        object.__setattr__(self, "env_keys", tuple(sorted(set(str(k) for k in self.env_keys))))
        object.__setattr__(self, "harness_specific", _freeze_mapping(self.harness_specific))

    def comparable_dict(self) -> dict[str, Any]:
        """Return canonical comparison view of resolved pairing/runtime settings."""
        return {
            "harness": self.harness,
            "harness_version": self.harness_version,
            "provider": self.provider,
            "resolved_model": self.resolved_model,
            "resolved_effort": self.resolved_effort,
            "permission_profile": self.permission_profile,
            "flags": copy.deepcopy(dict(self.flags)),
            "mcp_enabled": self.mcp_enabled,
            "cwd_rebind_strategy": self.cwd_rebind_strategy.value,
            "harness_specific": copy.deepcopy(dict(self.harness_specific)),
        }

    def pairing_fingerprint(self) -> str:
        """Deterministic SHA-256 fingerprint of the resolved pairing + flags for comparisons."""
        encoded = json.dumps(self.comparable_dict(), sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        return hashlib.sha256(encoded).hexdigest()

    def diff(self, other: ResolvedLaunchSettings) -> dict[str, tuple[Any, Any]]:
        """Return field-by-field differences between two resolved launch settings."""
        left = self.comparable_dict()
        right = other.comparable_dict()
        differences: dict[str, tuple[Any, Any]] = {}
        for key in sorted(set(left.keys()) | set(right.keys())):
            if left.get(key) != right.get(key):
                differences[key] = (left.get(key), right.get(key))
        return differences

    def to_dict(self) -> dict[str, Any]:
        return {
            "harness": self.harness,
            "harness_version": self.harness_version,
            "provider": self.provider,
            "requested_model": self.requested_model,
            "resolved_model": self.resolved_model,
            "requested_effort": self.requested_effort,
            "resolved_effort": self.resolved_effort,
            "permission_profile": self.permission_profile,
            "argv": list(self.argv),
            "flags": copy.deepcopy(dict(self.flags)),
            "env_keys": list(self.env_keys),
            "cwd": self.cwd,
            "mcp_enabled": self.mcp_enabled,
            "cwd_rebind_strategy": self.cwd_rebind_strategy.value,
            "harness_specific": copy.deepcopy(dict(self.harness_specific)),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ResolvedLaunchSettings:
        return cls(
            harness=str(data["harness"]),
            harness_version=str(data.get("harness_version", "unknown")),
            provider=str(data.get("provider", "unknown")),
            requested_model=str(data["requested_model"]),
            resolved_model=str(data["resolved_model"]),
            requested_effort=(
                str(data["requested_effort"]) if data.get("requested_effort") is not None else None
            ),
            resolved_effort=(
                str(data["resolved_effort"]) if data.get("resolved_effort") is not None else None
            ),
            permission_profile=str(data.get("permission_profile", "default")),
            argv=tuple(str(a) for a in data.get("argv", ())),
            flags=dict(data.get("flags", {})),
            env_keys=tuple(str(k) for k in data.get("env_keys", ())),
            cwd=str(data["cwd"]) if data.get("cwd") is not None else None,
            mcp_enabled=bool(data.get("mcp_enabled", False)),
            cwd_rebind_strategy=CwdRebindStrategy(
                str(data.get("cwd_rebind_strategy", CwdRebindStrategy.SYMLINK_LIVE.value))
            ),
            harness_specific=dict(data.get("harness_specific", {})),
        )


@dataclass(frozen=True, slots=True)
class SessionSpawnSpec:
    """Typed launch specification passed to SessionPort.spawn (arch §10.6)."""

    run_id: RunId
    agent_id: str
    harness: str
    argv: tuple[str, ...]
    cwd: str | None = None
    env: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    name: str | None = None
    labels: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    no_parent: bool = True
    outlive_parent: bool = True
    no_notify: bool = True
    resolved_settings: ResolvedLaunchSettings | None = None
    capability_descriptor: HarnessCapabilityDescriptor | None = None

    def __post_init__(self) -> None:
        if not self.agent_id:
            msg = "agent_id must be non-empty"
            raise ValueError(msg)
        if not self.harness:
            msg = "harness must be non-empty"
            raise ValueError(msg)
        if not self.argv:
            msg = "argv must contain at least the executable"
            raise ValueError(msg)
        object.__setattr__(self, "argv", tuple(str(a) for a in self.argv))
        object.__setattr__(self, "env", _freeze_str_mapping(self.env))
        object.__setattr__(self, "labels", _freeze_str_mapping(self.labels))

    def effective_labels(self) -> dict[str, str]:
        """Return launch labels with mandatory swarm_run, swarm_agent, swarmh enforced."""
        merged = dict(self.labels)
        merged[LABEL_SWARM_RUN] = str(self.run_id)
        merged[LABEL_SWARM_AGENT] = self.agent_id
        merged[LABEL_SWARM_HARNESS] = self.harness
        return merged


@dataclass(frozen=True, slots=True)
class SessionStatus:
    """Observed status snapshot of one managed session (arch §10.6)."""

    session_id: str
    state: SessionState
    run_id: RunId | None = None
    agent_id: str | None = None
    harness: str | None = None
    turn: int = 0
    exit_code: int | None = None
    reason: str | None = None
    blocked_kind: str | None = None
    message: str | None = None
    labels: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    cwd: str | None = None
    no_parent: bool = True
    outlive_parent: bool = True
    limit: LimitKind | None = None
    retry_after_s: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "labels", _freeze_str_mapping(self.labels))

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "state": self.state.value,
            "run_id": str(self.run_id) if self.run_id is not None else None,
            "agent_id": self.agent_id,
            "harness": self.harness,
            "turn": self.turn,
            "exit_code": self.exit_code,
            "reason": self.reason,
            "blocked_kind": self.blocked_kind,
            "message": self.message,
            "labels": dict(self.labels),
            "cwd": self.cwd,
            "no_parent": self.no_parent,
            "outlive_parent": self.outlive_parent,
            "limit": self.limit.value if self.limit is not None else None,
            "retry_after_s": self.retry_after_s,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SessionStatus:
        raw_run = data.get("run_id")
        raw_limit = data.get("limit")
        return cls(
            session_id=str(data["session_id"]),
            state=SessionState(str(data["state"])),
            run_id=RunId(str(raw_run)) if raw_run is not None else None,
            agent_id=str(data["agent_id"]) if data.get("agent_id") is not None else None,
            harness=str(data["harness"]) if data.get("harness") is not None else None,
            turn=int(data.get("turn", 0)),
            exit_code=int(data["exit_code"]) if data.get("exit_code") is not None else None,
            reason=str(data["reason"]) if data.get("reason") is not None else None,
            blocked_kind=(
                str(data["blocked_kind"]) if data.get("blocked_kind") is not None else None
            ),
            message=str(data["message"]) if data.get("message") is not None else None,
            labels={str(k): str(v) for k, v in dict(data.get("labels", {})).items()},
            cwd=str(data["cwd"]) if data.get("cwd") is not None else None,
            no_parent=bool(data.get("no_parent", True)),
            outlive_parent=bool(data.get("outlive_parent", True)),
            limit=LimitKind(str(raw_limit)) if raw_limit is not None else None,
            retry_after_s=(
                float(data["retry_after_s"]) if data.get("retry_after_s") is not None else None
            ),
        )


@dataclass(frozen=True, slots=True)
class SendReceipt:
    """Outcome of a turn-gated SessionPort.send call."""

    session_id: str
    delivered: bool
    queued: bool = False
    turn: int = 0
    status_at_send: SessionState = SessionState.IDLE
    started: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "delivered": self.delivered,
            "queued": self.queued,
            "turn": self.turn,
            "status_at_send": self.status_at_send.value,
            "started": self.started,
        }


@dataclass(frozen=True, slots=True)
class InterruptResult:
    """Outcome of SessionPort.interrupt (preempting a working turn without killing the session)."""

    session_id: str
    outcome: str
    key: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "outcome": self.outcome,
            "key": self.key,
        }


@dataclass(frozen=True, slots=True)
class SessionEvent:
    """Ordered push-telemetry event emitted by a SessionPort subscription (arch §10.6)."""

    seq: int
    session_id: str
    kind: SessionEventKind
    run_id: RunId | None = None
    state: SessionState | None = None
    turn: int | None = None
    exit_code: int | None = None
    reason: str | None = None
    blocked_kind: str | None = None
    limit: LimitKind | None = None
    retry_after_s: float | None = None
    data: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "data", _freeze_mapping(self.data))

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "session_id": self.session_id,
            "kind": self.kind.value,
            "run_id": str(self.run_id) if self.run_id is not None else None,
            "state": self.state.value if self.state is not None else None,
            "turn": self.turn,
            "exit_code": self.exit_code,
            "reason": self.reason,
            "blocked_kind": self.blocked_kind,
            "limit": self.limit.value if self.limit is not None else None,
            "retry_after_s": self.retry_after_s,
            "data": copy.deepcopy(dict(self.data)),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SessionEvent:
        raw_run = data.get("run_id")
        raw_state = data.get("state")
        raw_limit = data.get("limit")
        return cls(
            seq=int(data["seq"]),
            session_id=str(data["session_id"]),
            kind=SessionEventKind(str(data["kind"])),
            run_id=RunId(str(raw_run)) if raw_run is not None else None,
            state=SessionState(str(raw_state)) if raw_state is not None else None,
            turn=int(data["turn"]) if data.get("turn") is not None else None,
            exit_code=int(data["exit_code"]) if data.get("exit_code") is not None else None,
            reason=str(data["reason"]) if data.get("reason") is not None else None,
            blocked_kind=(
                str(data["blocked_kind"]) if data.get("blocked_kind") is not None else None
            ),
            limit=LimitKind(str(raw_limit)) if raw_limit is not None else None,
            retry_after_s=(
                float(data["retry_after_s"]) if data.get("retry_after_s") is not None else None
            ),
            data=dict(data.get("data", {})),
        )


@runtime_checkable
class SessionSubscription(Protocol):
    """Closeable iterator of ordered SessionEvent telemetry for a run."""

    def __iter__(self) -> Iterator[SessionEvent]: ...

    def __next__(self) -> SessionEvent: ...

    def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class HarnessLaunchRequest:
    """High-level agent launch request resolved by a HarnessDriverPort (arch §10.7, §10.8)."""

    run_id: RunId
    agent_id: str
    model: str | None = None
    effort: str | None = None
    cwd: str | None = None
    task_prompt: str | None = None
    system_prompt: str | None = None
    permission_profile: str = "default"
    mcp_config: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    extra_options: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    env: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    labels: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    name: str | None = None
    surface: AgentSurface | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "mcp_config", _freeze_mapping(self.mcp_config))
        object.__setattr__(self, "extra_options", _freeze_mapping(self.extra_options))
        object.__setattr__(self, "env", _freeze_str_mapping(self.env))
        object.__setattr__(self, "labels", _freeze_str_mapping(self.labels))


@dataclass(frozen=True, slots=True)
class ResolvedLaunchPlan:
    """Concrete spawn spec + resolved settings + descriptor produced by a HarnessDriverPort."""

    spawn_spec: SessionSpawnSpec
    resolved_settings: ResolvedLaunchSettings
    capability_descriptor: HarnessCapabilityDescriptor


@dataclass(frozen=True, slots=True)
class TrustLease:
    """Reference-counted trust/permission lease acquired by a harness driver (arch §10.8)."""

    lease_id: str
    harness: str
    run_id: RunId
    agent_id: str
    workspace_path: str
    owner_pid: int
    preexisting: bool = False


@dataclass(frozen=True, slots=True)
class TrustReconciliationReport:
    """Summary of stale trust leases cleaned up during startup reconciliation (arch §10.8)."""

    removed_lease_ids: tuple[str, ...] = ()
    cleaned_workspaces: tuple[str, ...] = ()
    retained_workspaces: tuple[str, ...] = ()


__all__ = [
    "LABEL_SWARM_AGENT",
    "LABEL_SWARM_HARNESS",
    "LABEL_SWARM_RUN",
    "CapabilitySupports",
    "CwdRebindStrategy",
    "HarnessCapabilityDescriptor",
    "HarnessLaunchRequest",
    "HealthCapabilities",
    "InterruptResult",
    "LimitCapabilities",
    "LimitKind",
    "PermissionChangeSupport",
    "ResolvedLaunchPlan",
    "ResolvedLaunchSettings",
    "SendReceipt",
    "SessionEvent",
    "SessionEventKind",
    "SessionSpawnSpec",
    "SessionState",
    "SessionStatus",
    "SessionSubscription",
    "TrustLease",
    "TrustReconciliationReport",
]
