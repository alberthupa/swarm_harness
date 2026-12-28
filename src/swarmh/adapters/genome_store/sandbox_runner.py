"""Isolated networkless RLIMIT subprocess conformance runner for Option-B overlays (M14, ADR 0026).

Executed as a child process by `FileGenomeStoreAdapter` with scrubbed environment variables,
CPU + address-space `resource.setrlimit` caps, disabled sockets, and restricted builtins.
Verifies:
1. SHA-256 digest of the overlay Python file matches the manifest.
2. Static AST safety (`validate_plugin_source`).
3. Instantiation of a single concrete `PluginInterface` (never `PluginKind.EVALUATOR`) matching
   the declared `expected_kind`.
4. Full `PluginConformanceKit` + `assert_plugin_effects_pure` over a deterministic synthetic
   event stream with deeply frozen read-only `PluginContext` (any `ctx.state[...] = ...` mutation
   raises `TypeError` and fails certification) and two-pass replay determinism.

Imports strictly stdlib + `swarmh.core.domain` (leaf adapter purity preserved).
"""

from __future__ import annotations

import builtins
import copy
import hashlib
import importlib.util
import inspect
import json
import socket
import sys
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

from swarmh.core.domain import (
    ALLOWED_STDLIB_IMPORTS,
    Actor,
    ActorKind,
    AgentDirective,
    Clock,
    Done,
    Effect,
    Emit,
    Event,
    EventId,
    PhaseId,
    PluginInterface,
    PluginKind,
    ProposedPrimitive,
    RunId,
    validate_plugin_source,
)

ALLOWED_EFFECT_TYPES = (AgentDirective, ProposedPrimitive, Emit, Done)
_DEFAULT_CPU_LIMIT_S = 5
_DEFAULT_MEMORY_LIMIT_BYTES = 256 * 1024 * 1024


def _deep_freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _deep_freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_deep_freeze(item) for item in value)
    if isinstance(value, tuple):
        return tuple(_deep_freeze(item) for item in value)
    return copy.deepcopy(value)


class _SandboxClock:
    def __init__(self, now_dt: datetime | None = None, mono: float = 100.0) -> None:
        self._now = now_dt or datetime(2026, 12, 23, 10, 0, tzinfo=UTC)
        self._mono = mono

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._mono


class _SandboxPluginContext:
    __slots__ = ("_clock", "_phase_id", "_run_id", "_state")

    def __init__(
        self,
        *,
        run_id: RunId,
        phase_id: PhaseId | None,
        clock: Clock,
        state: Mapping[str, Any],
    ) -> None:
        self._run_id = run_id
        self._phase_id = phase_id
        self._clock = clock
        self._state: Mapping[str, Any] = _deep_freeze(dict(state))

    @property
    def run_id(self) -> RunId:
        return self._run_id

    @property
    def phase_id(self) -> PhaseId | None:
        return self._phase_id

    @property
    def clock(self) -> Clock:
        return self._clock

    @property
    def state(self) -> Mapping[str, Any]:
        return self._state


def assert_plugin_effects_pure(
    effects: Iterable[object],
    *,
    kind: PluginKind,
    phase: str,
) -> tuple[Effect, ...]:
    """Validate every item returned by an Option-B plugin is a pure Effect legal for its kind."""
    if isinstance(effects, (str, bytes, Mapping)):
        msg = f"{phase}: plugin returned '{type(effects).__name__}' instead of an Effects iterable"
        raise TypeError(msg)
    validated: list[Effect] = []
    for item in effects:
        if not isinstance(item, ALLOWED_EFFECT_TYPES):
            msg = f"{phase}: plugin returned forbidden non-Effect object: {type(item).__name__}"
            raise TypeError(msg)
        if kind is PluginKind.CONTROL_POLICY:
            if phase != "on_deactivate" and not isinstance(item, ProposedPrimitive):
                msg = (
                    f"{phase}: CONTROL_POLICY plugin returned forbidden effect "
                    f"'{type(item).__name__}' (only ProposedPrimitive allowed)"
                )
                raise TypeError(msg)
            if phase == "on_deactivate" and not isinstance(item, (ProposedPrimitive, Done)):
                msg = (
                    f"{phase}: CONTROL_POLICY plugin returned forbidden deactivate effect "
                    f"'{type(item).__name__}'"
                )
                raise TypeError(msg)
        elif (
            kind is PluginKind.DIAGNOSTIC
            and phase != "on_deactivate"
            and not (isinstance(item, Emit) and item.event_type == "diagnostic.raised")
        ):
            msg = (
                f"{phase}: DIAGNOSTIC plugin may only Emit('diagnostic.raised'), got "
                f"'{type(item).__name__}'"
            )
            raise TypeError(msg)
        validated.append(item)
    return tuple(validated)


def _synthetic_stream(run_id: RunId) -> tuple[dict[str, Any], tuple[Event, ...]]:
    ts = "2026-12-23T10:00:00Z"
    phase_id = PhaseId("phase_1")
    user = Actor(kind=ActorKind.USER, id="user")
    agent_a = Actor(kind=ActorKind.SWARM_AGENT, id="agent_a")
    service = Actor(kind=ActorKind.SERVICE, id="evaluator")
    state = {
        "run_id": str(run_id),
        "at_seq": 4,
        "aim": "Synthetic conformance test run",
        "status": "running",
        "topology": "blackboard",
        "interaction_protocol": "independent_exploration",
        "decision_protocol": "majority",
        "active_agents": ["agent_a", "agent_b"],
        "roster": {
            "agent_a": {"agent_id": "agent_a", "role": "explorer", "status": "idle"},
            "agent_b": {"agent_id": "agent_b", "role": "explorer", "status": "idle"},
        },
        "candidates": {
            "cand_1": {"candidate_id": "cand_1", "author_id": "agent_a", "current_revision": 1}
        },
        "hypotheses": {},
        "posts": [],
        "claims": {},
        "phases": [{"phase_id": "phase_1", "index": 1}],
        "evaluations": {},
        "checkpoints": {},
        "pending_checkpoints": {},
        "budget": {"total_cost_usd": 0.12, "total_tokens": 1200},
    }
    events = (
        Event(
            event_id=EventId("ev_syn_0001"),
            run_id=run_id,
            seq=1,
            timestamp=ts,
            actor=user,
            type="run.created",
            payload={"aim": "Synthetic conformance test run"},
            phase_id=phase_id,
        ),
        Event(
            event_id=EventId("ev_syn_0002"),
            run_id=run_id,
            seq=2,
            timestamp=ts,
            actor=user,
            type="phase.started",
            payload={
                "phase_id": "phase_1",
                "topology": "blackboard",
                "interaction": "independent_exploration",
                "decision": "majority",
            },
            phase_id=phase_id,
        ),
        Event(
            event_id=EventId("ev_syn_0003"),
            run_id=run_id,
            seq=3,
            timestamp=ts,
            actor=agent_a,
            type="candidate.published",
            payload={"candidate_id": "cand_1", "revision": 1, "summary": "proposal"},
            phase_id=phase_id,
        ),
        Event(
            event_id=EventId("ev_syn_0004"),
            run_id=run_id,
            seq=4,
            timestamp=ts,
            actor=service,
            type="evaluation.checkpoint.completed",
            payload={"checkpoint_id": "cp_1", "best_score": 0.65, "status": "completed"},
            phase_id=phase_id,
        ),
        Event(
            event_id=EventId("ev_syn_0005"),
            run_id=run_id,
            seq=5,
            timestamp=ts,
            actor=service,
            type="diagnostic.raised",
            payload={"diagnostic": "stagnation", "subject": "phase_1", "severity": "warning"},
            phase_id=phase_id,
        ),
        Event(
            event_id=EventId("ev_syn_0006"),
            run_id=run_id,
            seq=6,
            timestamp=ts,
            actor=service,
            type="phase.exit_condition_met",
            payload={"protocol": "independent_exploration"},
            phase_id=phase_id,
        ),
    )
    return state, events


def _restricted_import(
    name: str,
    globals_dict: Mapping[str, Any] | None = None,
    locals_dict: Mapping[str, Any] | None = None,
    fromlist: tuple[str, ...] = (),
    level: int = 0,
) -> Any:
    if level != 0:
        raise ImportError("relative imports are forbidden in genome sandbox")
    if (
        name == "__future__"
        or name == "swarmh.core.domain"
        or name.startswith("swarmh.core.domain.")
    ):
        return builtins.__import__(name, globals_dict, locals_dict, fromlist, level)
    top = name.split(".", 1)[0]
    if top in ALLOWED_STDLIB_IMPORTS:
        return builtins.__import__(name, globals_dict, locals_dict, fromlist, level)
    raise ImportError(f"import '{name}' is not allowed in genome sandbox")


def _safe_builtins() -> dict[str, Any]:
    forbidden = {
        "open",
        "eval",
        "exec",
        "compile",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
        "dir",
        "type",
        "breakpoint",
        "input",
        "memoryview",
        "__import__",
    }
    allowed = {k: v for k, v in vars(builtins).items() if k not in forbidden}
    allowed["__import__"] = _restricted_import
    return allowed


def _load_plugin_from_file(file_path: Path, expected_kind: str) -> PluginInterface:
    module_name = (
        f"_swarmh_genome_overlay_{hashlib.sha256(str(file_path).encode()).hexdigest()[:12]}"
    )
    spec = importlib.util.spec_from_file_location(module_name, str(file_path))
    if spec is None or spec.loader is None:
        raise ValueError(f"could not create module spec for '{file_path}'")
    module = importlib.util.module_from_spec(spec)
    module.__dict__["__builtins__"] = _safe_builtins()
    spec.loader.exec_module(module)

    factory = getattr(module, "create_plugin", None)
    plugin: Any = None
    if callable(factory):
        plugin = factory()
    else:
        candidates: list[type[Any]] = []
        for _, obj in inspect.getmembers(module, inspect.isclass):
            if obj.__module__ != module_name:
                continue
            if all(
                hasattr(obj, attr)
                for attr in (
                    "id",
                    "version",
                    "kind",
                    "config_schema",
                    "on_activate",
                    "on_event",
                    "on_deactivate",
                )
            ):
                candidates.append(obj)
        if len(candidates) != 1:
            raise ValueError(
                f"overlay module must define create_plugin() or exactly one PluginInterface class "
                f"(found {len(candidates)})"
            )
        plugin = candidates[0]()

    if not isinstance(plugin, PluginInterface):
        raise TypeError(
            f"loaded object '{type(plugin).__name__}' does not implement PluginInterface"
        )
    if plugin.kind is PluginKind.EVALUATOR:
        raise ValueError("PluginKind.EVALUATOR is forbidden in RSI overlays")
    if plugin.kind.value != expected_kind:
        raise ValueError(
            f"overlay plugin kind mismatch: declared '{expected_kind}', got '{plugin.kind.value}'"
        )
    if not isinstance(plugin.id, str) or not plugin.id.strip():
        raise ValueError("overlay plugin id must be non-empty")
    if not isinstance(plugin.version, str) or not plugin.version.strip():
        raise ValueError("overlay plugin version must be non-empty")
    if not isinstance(plugin.config_schema, Mapping):
        raise TypeError("overlay plugin config_schema must be a Mapping")
    json.dumps(dict(plugin.config_schema))
    return plugin


def _serialize_effects(effects: tuple[Effect, ...]) -> list[str]:
    return [repr(eff) for eff in effects]


def run_plugin_conformance_kit(
    file_path: Path, *, expected_sha256: str, expected_kind: str
) -> dict[str, Any]:
    """Execute SHA-256 + AST + 2-pass `PluginConformanceKit` + purity checks."""
    raw = file_path.read_bytes()
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != expected_sha256:
        raise ValueError(f"sha256 mismatch: expected {expected_sha256}, got {actual_sha}")
    source = raw.decode("utf-8")
    validate_plugin_source(source)

    traces: list[list[list[str]]] = []
    plugin_id = ""
    plugin_version = ""
    for pass_idx in range(2):
        plugin = _load_plugin_from_file(file_path, expected_kind)
        plugin_id = plugin.id
        plugin_version = plugin.version
        run_id = RunId(f"run_conformance_{pass_idx}")
        state, events = _synthetic_stream(run_id)
        ctx = _SandboxPluginContext(
            run_id=run_id,
            phase_id=PhaseId("phase_1"),
            clock=_SandboxClock(),
            state=state,
        )
        pass_trace: list[list[str]] = []
        act = assert_plugin_effects_pure(
            plugin.on_activate(ctx, {}), kind=plugin.kind, phase="on_activate"
        )
        pass_trace.append(_serialize_effects(act))
        for ev in events:
            effs = assert_plugin_effects_pure(
                plugin.on_event(ctx, ev), kind=plugin.kind, phase=f"on_event({ev.type})"
            )
            pass_trace.append(_serialize_effects(effs))
        deact = assert_plugin_effects_pure(
            plugin.on_deactivate(ctx), kind=plugin.kind, phase="on_deactivate"
        )
        pass_trace.append(_serialize_effects(deact))
        traces.append(pass_trace)

    if traces[0] != traces[1]:
        raise ValueError("overlay plugin failed determinism check across identical replay streams")

    return {
        "certified": True,
        "plugin_id": plugin_id,
        "plugin_version": plugin_version,
        "kind": expected_kind,
        "sha256": actual_sha,
    }


def _set_rlimit_capped(resource_mod: Any, limit_const: int, target: int) -> bool:
    """Apply an upper rlimit without exceeding the existing hard limit (macOS-safe)."""
    try:
        _soft, hard = resource_mod.getrlimit(limit_const)
    except (OSError, ValueError):
        return False
    inf = getattr(resource_mod, "RLIM_INFINITY", -1)
    effective_hard = target if (hard == inf or target < hard) else hard
    effective_soft = (
        target if (effective_hard == inf or target <= effective_hard) else effective_hard
    )
    try:
        resource_mod.setrlimit(limit_const, (effective_soft, effective_hard))
        return True
    except (OSError, ValueError):
        return False


def _apply_os_sandbox(*, cpu_limit_s: int, memory_limit_bytes: int) -> None:
    # Block network sockets inside the child process (defense-in-depth).
    def _blocked_socket(*_args: Any, **_kwargs: Any) -> Any:
        raise PermissionError("network access is disabled in genome overlay sandbox")

    socket.socket = _blocked_socket  # type: ignore[assignment,misc]
    socket.create_connection = _blocked_socket

    try:
        import resource

        if cpu_limit_s > 0:
            _set_rlimit_capped(resource, resource.RLIMIT_CPU, cpu_limit_s)
        if memory_limit_bytes > 0 and not _set_rlimit_capped(
            resource, resource.RLIMIT_AS, memory_limit_bytes
        ):
            _set_rlimit_capped(resource, resource.RLIMIT_DATA, memory_limit_bytes)
    except ImportError:
        pass


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 3:
        sys.stdout.write(
            json.dumps(
                {
                    "certified": False,
                    "error": "usage: sandbox_runner FILE SHA256 KIND [CPU_S] [MEM_MB]",
                }
            )
        )
        return 2
    file_path = Path(args[0])
    expected_sha = args[1]
    expected_kind = args[2]
    cpu_s = int(args[3]) if len(args) > 3 else _DEFAULT_CPU_LIMIT_S
    mem_mb = int(args[4]) if len(args) > 4 else (_DEFAULT_MEMORY_LIMIT_BYTES // (1024 * 1024))

    memory_limit_bytes = mem_mb * 1024 * 1024
    _apply_os_sandbox(cpu_limit_s=cpu_s, memory_limit_bytes=memory_limit_bytes)
    import tracemalloc

    if memory_limit_bytes > 0:
        tracemalloc.start()
    try:
        result = run_plugin_conformance_kit(
            file_path,
            expected_sha256=expected_sha,
            expected_kind=expected_kind,
        )
        if memory_limit_bytes > 0 and tracemalloc.is_tracing():
            _current, peak_bytes = tracemalloc.get_traced_memory()
            if peak_bytes > memory_limit_bytes:
                raise MemoryError(
                    f"overlay peak allocation {peak_bytes} bytes exceeded "
                    f"sandbox limit {memory_limit_bytes} bytes"
                )
    except BaseException as exc:
        sys.stdout.write(
            json.dumps(
                {
                    "certified": False,
                    "error": f"{type(exc).__name__}: {exc}",
                },
                sort_keys=True,
            )
        )
        return 1
    finally:
        if tracemalloc.is_tracing():
            tracemalloc.stop()
    sys.stdout.write(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover - subprocess entrypoint
    raise SystemExit(main())
