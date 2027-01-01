"""`swarmhd` process: the composition root behind the local control socket (M8-T1, arch §14).

`python -m swarmh.core.daemon --state-dir DIR` builds a `SwarmDaemon` over SQLite
storage, exposes it through `ControlGateway` on `DIR/swarmhd.sock`, and drives kernel timers.
Clients authenticate with a token from `DIR/tokens/` (mode 0600): `user.token` binds the
`user` actor, `operator.token` the `operator` actor, and `agents/<id>.token` binds each
spawned `swarm_agent` (arch §8.1: the actor is derived from an authenticated token, never
from a client-supplied field).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import os
import re
import signal
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from types import FrameType
from typing import Any

from swarmh.adapters.control_socket import (
    UnixSocketServer,
    binary_on_path,
    prune_stale_daemon_records,
    read_or_create_token,
    register_daemon_record,
    unregister_daemon_record,
)
from swarmh.adapters.control_websocket import LoopbackWebServer
from swarmh.adapters.evaluator_deterministic import DeterministicVerifierAdapter
from swarmh.adapters.evaluator_document import DocumentRulesEvaluator, workspace_loader
from swarmh.adapters.evaluator_fake import FakeEvaluatorAdapter
from swarmh.adapters.genome_store import FileGenomeStoreAdapter
from swarmh.adapters.harness_agy import AgyHarnessDriver
from swarmh.adapters.harness_claude import ClaudeHarnessDriver
from swarmh.adapters.harness_codex import CodexHarnessDriver
from swarmh.adapters.harness_fake import FakeHarnessDriver
from swarmh.adapters.harness_opencode import OpenCodeHarnessDriver
from swarmh.adapters.harness_pi import PiHarnessDriver
from swarmh.adapters.health_local import LocalHealthChecker
from swarmh.adapters.session_fake import FakeSessionAdapter
from swarmh.adapters.session_hc import HcSessionAdapter
from swarmh.adapters.storage_sqlite import SqliteLedgerAdapter, SqliteStorageAdapter
from swarmh.adapters.surface import PackError, PackStore, diagnose_surface
from swarmh.adapters.user_config import DotEnvUserEnvAdapter, JsonUserConfigAdapter
from swarmh.adapters.workspace_fake import FakeWorkspaceAdapter
from swarmh.adapters.workspace_git import (
    GitWorkspaceAdapter,
    archive_run_bundle,
    resolve_archived_bundle,
)
from swarmh.core.api import ControlGateway, ExtensionMethod, default_principals
from swarmh.core.daemon.front import FrontAgentService
from swarmh.core.daemon.probe import AgentProbeService
from swarmh.core.daemon.runtime import SwarmDaemon
from swarmh.core.daemon.telemetry import TelemetrySyncService, parse_neon_sync_flag
from swarmh.core.domain import (
    Actor,
    ActorKind,
    AgentSurface,
    EvaluatorPort,
    Event,
    GenomeStorePort,
    HarnessDriverPort,
    HealthCheckerPort,
    NeonConfig,
    PluginKind,
    RunId,
    SessionEvent,
    SessionEventKind,
    SessionPort,
    SessionState,
    SessionStatus,
    SnapshotReader,
    StoragePort,
    TraceSinkPort,
    UserConfigPort,
    UserEnvPort,
    WorkspacePort,
)
from swarmh.sdk.paths import (
    DAEMONS_DIR_NAME,
    LEDGER_FILENAME,
    SOCKET_FILENAME,
    USER_ENV_FILENAME,
    WEB_INFO_FILENAME,
    daemon_registry_path,
    resolve_learning_home,
    resolve_user_config_path,
    resolve_user_env_path,
)
from swarmh.sdk.run_config import VALID_PERMISSION_PROFILES, plan_start

SOCKET_NAME = SOCKET_FILENAME
#: Written while the loopback web endpoint is up (M11-T1): `{url, ws_url, port, pid}`.
WEB_INFO_NAME = WEB_INFO_FILENAME
LEDGER_NAME = LEDGER_FILENAME
#: Ledger methods that write files or rewrite derived tables are user-only.
_USER_ONLY_LEDGER_METHODS = frozenset({"ledger.export", "ledger.rebuild", "ledger.distill"})
USER_TOKEN = "user.token"
OPERATOR_TOKEN = "operator.token"
_TICK_SECONDS = 0.25
_ACTIVE_RUN_STATUSES: frozenset[str] = frozenset(
    {"running", "evaluating", "deciding", "awaiting_approval"}
)
_KNOWN_HARNESSES: tuple[str, ...] = ("codex", "claude", "agy", "opencode", "pi")
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True, slots=True)
class DaemonPaths:
    state_dir: Path
    learning_home: Path | None = None
    config_path: Path | None = None
    env_path: Path | None = None

    def __post_init__(self) -> None:
        if self.learning_home is None:
            object.__setattr__(self, "learning_home", resolve_learning_home())
        if self.config_path is None:
            object.__setattr__(self, "config_path", resolve_user_config_path())
        if self.env_path is None:
            cfg = self.config_path
            assert cfg is not None
            default_env = (
                resolve_user_env_path()
                if os.environ.get("SWARMH_ENV_FILE")
                else cfg.parent / USER_ENV_FILENAME
            )
            object.__setattr__(self, "env_path", default_env)

    @property
    def resolved_learning_home(self) -> Path:
        assert self.learning_home is not None
        return self.learning_home

    @property
    def resolved_config_path(self) -> Path:
        assert self.config_path is not None
        return self.config_path

    @property
    def resolved_env_path(self) -> Path:
        assert self.env_path is not None
        return self.env_path

    @property
    def socket(self) -> Path:
        return self.state_dir / SOCKET_NAME

    @property
    def tokens(self) -> Path:
        return self.state_dir / "tokens"

    @property
    def store(self) -> Path:
        return self.state_dir / "store"

    @property
    def workspaces(self) -> Path:
        return self.state_dir / "workspaces"

    @property
    def daemons(self) -> Path:
        return self.resolved_learning_home / DAEMONS_DIR_NAME

    @property
    def daemon_registry_file(self) -> Path:
        return daemon_registry_path(self.state_dir, self.daemons)

    @property
    def ledger(self) -> Path:
        return self.resolved_learning_home / LEDGER_NAME

    @property
    def genomes(self) -> Path:
        return self.resolved_learning_home / "genomes"

    @property
    def bundles(self) -> Path:
        return self.resolved_learning_home / "bundles"

    @property
    def suites(self) -> Path:
        return self.resolved_learning_home / "suites"

    @property
    def web_info(self) -> Path:
        return self.state_dir / WEB_INFO_NAME


def web_static_dir() -> Path:
    """The web cockpit's static files, shipped as package data (M11-T2).

    Read as *files*, not imported: the composition root never imports a client (arch §15).
    """
    return Path(str(resources.files("swarmh").joinpath("clients", "web", "static")))


def ensure_tokens(paths: DaemonPaths) -> tuple[str, str]:
    """Return (user_token, operator_token), creating 0600 token files on first start."""
    return (
        read_or_create_token(paths.tokens / USER_TOKEN),
        read_or_create_token(paths.tokens / OPERATOR_TOKEN),
    )


def _safe_token_stem(agent_id: str) -> str:
    cleaned = _SAFE_TOKEN_RE.sub("_", agent_id).strip("._")
    return cleaned or "agent"


def _build_drivers(session: str) -> dict[str, HarnessDriverPort]:
    if session == "fake":
        return {
            **{name: FakeHarnessDriver(name) for name in _KNOWN_HARNESSES},
            "fake": FakeHarnessDriver("fake"),
        }
    factories: dict[str, Any] = {
        "codex": CodexHarnessDriver,
        "claude": ClaudeHarnessDriver,
        "agy": AgyHarnessDriver,
        "opencode": OpenCodeHarnessDriver,
        "pi": PiHarnessDriver,
    }
    # Probe all harness binaries concurrently so slow `--version` calls never stack serially.
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=len(factories), thread_name_prefix="swarmhd-driver"
    ) as pool:
        futures = {name: pool.submit(factory) for name, factory in factories.items()}
        return {name: fut.result() for name, fut in futures.items()}


def _build_evaluators(
    paths: DaemonPaths,
    session: str,
    *,
    workspace: WorkspacePort | None = None,
    storage: StoragePort | None = None,
) -> dict[str, EvaluatorPort]:
    reader = workspace if isinstance(workspace, SnapshotReader) else None
    evaluators: dict[str, EvaluatorPort] = {
        "eval:document": DocumentRulesEvaluator(
            workspace_loader(paths.state_dir.parent),
            evaluator_id="eval:document",
        ),
        "eval:deterministic": DeterministicVerifierAdapter(
            evaluator_id="eval:deterministic",
            snapshot_reader=reader,
            storage=storage,
        ),
    }
    if session == "fake":
        evaluators["eval:fake"] = FakeEvaluatorAdapter(evaluator_id="eval:fake")
    return evaluators


def _build_workspace(paths: DaemonPaths, session: str) -> WorkspacePort:
    if session == "fake":
        return FakeWorkspaceAdapter(paths.workspaces)
    return GitWorkspaceAdapter(paths.workspaces)


def _build_health_checkers(
    drivers: Mapping[str, HarnessDriverPort],
    session_port: SessionPort,
    session: str,
) -> dict[str, HealthCheckerPort]:
    return {
        name: LocalHealthChecker(driver, session_port, probe=(session != "fake"))
        for name, driver in drivers.items()
    }


def _session_port(
    kind: str,
    hc_binary: str,
    drivers: Mapping[str, HarnessDriverPort],
) -> SessionPort:
    if kind == "fake":
        return FakeSessionAdapter()
    if kind == "hc":
        if not binary_on_path(hc_binary):
            msg = f"'{hc_binary}' not found on PATH; install hc or start with --session fake"
            raise SystemExit(msg)
        descriptors = {name: drv.capability_descriptor() for name, drv in drivers.items()}
        return HcSessionAdapter(hc_binary=hc_binary, descriptors=descriptors)
    msg = f"unknown session adapter '{kind}'"
    raise SystemExit(msg)


def _status_to_session_event(run_id: RunId, status: SessionStatus, seq: int) -> SessionEvent:
    data: dict[str, Any] = {"labels": dict(status.labels)}
    if status.agent_id is not None:
        data["agent_id"] = status.agent_id
    if status.message is not None:
        data["message"] = status.message
    return SessionEvent(
        seq=seq,
        session_id=status.session_id,
        kind=SessionEventKind.STATUS,
        run_id=run_id,
        state=status.state,
        turn=status.turn,
        exit_code=status.exit_code,
        reason=status.reason,
        blocked_kind=status.blocked_kind,
        data=data,
    )


class _SessionEventPump:
    """Bridges live `SessionPort.subscribe(run_id)` streams into `AgentManager` (ADR 0022)."""

    def __init__(
        self,
        session_port: SessionPort,
        daemon: SwarmDaemon,
        runtime_lock: threading.RLock,
    ) -> None:
        self._session_port = session_port
        self._daemon = daemon
        self._runtime_lock = runtime_lock
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._subs: dict[RunId, Any] = {}
        self._threads: dict[RunId, threading.Thread] = {}

    def ensure_run(self, run_id: RunId) -> None:
        with self._lock:
            existing = self._threads.get(run_id)
            if self._closed.is_set() or (existing is not None and existing.is_alive()):
                return
            thread = threading.Thread(
                target=self._pump_run,
                args=(run_id,),
                name=f"swarmhd-session-pump-{run_id}",
                daemon=True,
            )
            self._threads[run_id] = thread
            thread.start()

    def stop_run(self, run_id: RunId) -> None:
        with self._lock:
            sub = self._subs.pop(run_id, None)
            self._threads.pop(run_id, None)
        if sub is not None:
            close_fn = getattr(sub, "close", None)
            if callable(close_fn):
                with contextlib.suppress(Exception):
                    close_fn()

    def close(self) -> None:
        with self._lock:
            self._closed.set()
            subs = list(self._subs.values())
            threads = list(self._threads.values())
            self._subs.clear()
            self._threads.clear()
        for sub in subs:
            close_fn = getattr(sub, "close", None)
            if callable(close_fn):
                with contextlib.suppress(Exception):
                    close_fn()
        for thread in threads:
            thread.join(timeout=1.5)

    def _sync_live_sessions(self, run_id: RunId, seq: int) -> None:
        try:
            statuses = self._session_port.list_sessions(run_id=run_id, include_finished=False)
        except Exception:
            return
        for status in statuses:
            synth = _status_to_session_event(run_id, status, seq)
            with self._runtime_lock, contextlib.suppress(Exception):
                self._daemon.agent_manager.ingest_session_event(synth)

    def _pump_run(self, run_id: RunId) -> None:
        sub: Any = None
        try:
            sub = self._session_port.subscribe(run_id)
            with self._lock:
                if self._closed.is_set() or run_id not in self._threads:
                    close_fn = getattr(sub, "close", None)
                    if callable(close_fn):
                        with contextlib.suppress(Exception):
                            close_fn()
                    return
                self._subs[run_id] = sub

            for event in sub:
                if self._closed.is_set():
                    break
                if event.kind is SessionEventKind.SNAPSHOT:
                    self._sync_live_sessions(run_id, event.seq)
                    continue
                with self._runtime_lock, contextlib.suppress(Exception):
                    self._daemon.agent_manager.ingest_session_event(event)
        except Exception:
            return
        finally:
            if sub is not None:
                close_fn = getattr(sub, "close", None)
                if callable(close_fn):
                    with contextlib.suppress(Exception):
                        close_fn()
            with self._lock:
                if self._subs.get(run_id) is sub:
                    self._subs.pop(run_id, None)
                if self._threads.get(run_id) is threading.current_thread():
                    self._threads.pop(run_id, None)


class LocalSwarmd:
    """One swarmhd: storage + daemon + gateway + socket server + session pump + timer loop."""

    def __init__(
        self,
        state_dir: Path | str,
        *,
        learning_home: Path | str | None = None,
        config_path: Path | str | None = None,
        session: str = "fake",
        hc_binary: str = "hc",
        session_port: SessionPort | None = None,
        drivers: Mapping[str, HarnessDriverPort] | None = None,
        evaluators: Mapping[str, EvaluatorPort] | None = None,
        workspace: WorkspacePort | None = None,
        health_checkers: Mapping[str, HealthCheckerPort] | None = None,
        require_preflight: bool = False,
        extra_principals: Mapping[str, Actor] | None = None,
        web_port: int | None = None,
        neon_sync: bool | None = None,
        user_config: UserConfigPort | None = None,
        user_env: UserEnvPort | None = None,
        genome_store: GenomeStorePort | None = None,
        trace_sink_factory: Callable[[str, NeonConfig], TraceSinkPort] | None = None,
        neon_database_url: str | None = None,
        idle_timeout: float | None = None,
    ) -> None:
        self.paths = DaemonPaths(
            Path(state_dir).resolve(),
            learning_home=resolve_learning_home(learning_home),
            config_path=resolve_user_config_path(config_path),
        )
        self._session_mode = session
        self.pack_store = PackStore(self.paths.state_dir)
        user_token, operator_token = ensure_tokens(self.paths)
        self.storage = SqliteStorageAdapter(self.paths.store)
        self.ledger = SqliteLedgerAdapter(self.paths.ledger)
        self.genome_store: GenomeStorePort = (
            genome_store if genome_store is not None else FileGenomeStoreAdapter(self.paths.genomes)
        )
        self.user_config: UserConfigPort = (
            user_config
            if user_config is not None
            else JsonUserConfigAdapter(self.paths.resolved_config_path)
        )
        self.user_env: UserEnvPort = (
            user_env if user_env is not None else DotEnvUserEnvAdapter(self.paths.resolved_env_path)
        )

        effective_drivers = dict(drivers) if drivers is not None else _build_drivers(session)
        effective_session = (
            session_port
            if session_port is not None
            else _session_port(session, hc_binary, effective_drivers)
        )
        self._owns_session_port = session_port is None
        self._session_port = effective_session
        effective_workspace = (
            workspace if workspace is not None else _build_workspace(self.paths, session)
        )
        effective_evaluators = (
            dict(evaluators)
            if evaluators is not None
            else _build_evaluators(
                self.paths,
                session,
                workspace=effective_workspace,
                storage=self.storage,
            )
        )
        effective_health = (
            dict(health_checkers)
            if health_checkers is not None
            else _build_health_checkers(effective_drivers, effective_session, session)
        )

        self._drivers = effective_drivers
        self._harness_ids = tuple(effective_drivers)
        self._evaluator_ids = tuple(effective_evaluators)
        self._gateway_ready: ControlGateway | None = None
        self._session_pump: _SessionEventPump | None = None
        self._pending_agent_principals: dict[str, Actor] = {}

        def _archive_bundle(
            run_id: RunId,
            bundle_path: str,
            events: Any,
            metadata: Mapping[str, Any],
        ) -> Any:
            return archive_run_bundle(
                self.paths.bundles,
                run_id,
                bundle_path=bundle_path,
                events=events,
                metadata=metadata,
            )

        def _resolve_bundle(parent: RunId, bundle_path: str) -> str:
            if Path(bundle_path).is_file():
                return bundle_path
            archived = resolve_archived_bundle(self.paths.bundles, parent)
            return str(archived) if archived is not None else bundle_path

        self.daemon = SwarmDaemon(
            storage=self.storage,
            session_port=effective_session,
            drivers=effective_drivers,
            evaluators=effective_evaluators,
            default_evaluator_id=("eval:fake" if session == "fake" else None),
            workspace=effective_workspace,
            bundle_archiver=_archive_bundle,
            bundle_resolver=_resolve_bundle,
            health_checkers=effective_health,
            require_preflight=require_preflight,
            ledger=self.ledger,
            genome_store=self.genome_store,
            # A run none of whose agent sessions outlived the restart is over (ADR 0013).
            abandon_orphaned_runs=True,
            spawn_env_provider=self._agent_spawn_env,
            on_session_spawned=self._on_session_spawned,
            surface_provider=self._build_agent_surface,
        )
        env_neon_sync = (
            neon_sync
            if neon_sync is not None
            else parse_neon_sync_flag(os.environ.get("SWARMH_NEON_SYNC"))
        )

        def _resolve_neon_url() -> str | None:
            if neon_database_url is not None:
                return neon_database_url
            return os.environ.get("SWARMH_NEON_DATABASE_URL") or self.user_env.get(
                "SWARMH_NEON_DATABASE_URL"
            )

        self.telemetry = TelemetrySyncService(
            bus=self.daemon.bus,
            ledger=self.ledger,
            user_config=self.user_config,
            state_dir=str(self.paths.state_dir),
            storage=self.storage,
            env_sync_override=env_neon_sync,
            database_url_provider=_resolve_neon_url,
            sink_factory=trace_sink_factory,
        )
        self.front = FrontAgentService(
            state_dir=self.paths.state_dir,
            session_port=effective_session,
            drivers=effective_drivers,
            pack_store=self.pack_store,
            health_checkers=effective_health,
            working_dir=str(self.paths.state_dir.parent),
            hc_binary=hc_binary,
            probe_preflight=(session != "fake"),
        )
        learning = self.daemon.learning
        if learning is not None:
            self._check_active_environment_drift()
        extensions = (
            {
                name: ExtensionMethod(
                    handler,
                    user_only=name in _USER_ONLY_LEDGER_METHODS,
                    pass_actor=(name == "ledger.query"),
                )
                for name, handler in learning.wire_methods().items()
            }
            if learning is not None
            else {}
        )
        # `run.plan`: the launch `swarmh start` would submit, resolved for clients that cannot
        # read a config file themselves (the web cockpit). Read-only: it touches no run.
        extensions = {
            **extensions,
            "run.plan": ExtensionMethod(self._plan_run),
            "intake.advise": ExtensionMethod(self._intake_advise),
            "rsi.portfolio": ExtensionMethod(self._rsi_portfolio, pass_actor=True),
            "rsi.failure_clusters": ExtensionMethod(self._rsi_failure_clusters, pass_actor=True),
            "rsi.memory_lookup": ExtensionMethod(self._rsi_memory_lookup, pass_actor=True),
            "rsi.validate_genome": ExtensionMethod(self._rsi_validate_genome),
            "rsi.status": ExtensionMethod(self._rsi_status, pass_actor=True),
            "rsi.genomes": ExtensionMethod(self._rsi_genomes, pass_actor=True),
            "rsi.verdicts": ExtensionMethod(self._rsi_verdicts, pass_actor=True),
            "rsi.frontier": ExtensionMethod(self._rsi_frontier, pass_actor=True),
            "rsi.rollback": ExtensionMethod(self._rsi_rollback, user_only=True),
            "agent.brief": ExtensionMethod(self._agent_brief),
            "pack.list": ExtensionMethod(self._pack_list),
            "pack.add": ExtensionMethod(self._pack_add, user_only=True),
            "surface.doctor": ExtensionMethod(self._surface_doctor, user_only=True),
            "agents.probe": ExtensionMethod(self._agents_probe, pass_actor=True, non_blocking=True),
            "telemetry.status": ExtensionMethod(self._telemetry_status),
            "telemetry.configure": ExtensionMethod(self._telemetry_configure, user_only=True),
            "telemetry.flush": ExtensionMethod(self._telemetry_flush, user_only=True),
            "front.ensure": ExtensionMethod(self._front_ensure, user_only=True),
            "front.status": ExtensionMethod(self._front_status),
            "front.send": ExtensionMethod(self._front_send, user_only=True),
            "front.keys": ExtensionMethod(self._front_keys, user_only=True),
            "front.interrupt": ExtensionMethod(self._front_interrupt, user_only=True),
            "front.read": ExtensionMethod(self._front_read),
            "front.stop": ExtensionMethod(self._front_stop, user_only=True),
        }
        self._idle_timeout: float | None = (
            float(idle_timeout) if idle_timeout is not None and float(idle_timeout) > 0 else None
        )
        self._last_activity_monotonic = time.monotonic()
        self._activity_lock = threading.Lock()
        self.gateway = ControlGateway(
            self.daemon.bus,
            principals={
                **default_principals(user_token, operator_token),
                **self._pending_agent_principals,
                **dict(extra_principals or {}),
            },
            on_shutdown=self.stop,
            on_activity=self._on_gateway_activity,
            extensions=extensions,
        )
        self._gateway_ready = self.gateway
        self.probe_service = AgentProbeService(
            drivers=effective_drivers,
            health_checkers=effective_health,
            bus=self.daemon.bus,
            runtime_lock=self.gateway.runtime_lock,
            default_working_dir=str(self.paths.state_dir.parent),
        )
        self.daemon.evaluation_coordinator.bind_runtime_lock(self.gateway.runtime_lock)
        self._session_pump = _SessionEventPump(
            effective_session,
            self.daemon,
            self.gateway.runtime_lock,
        )
        self._unsubscribe_pump = self.daemon.bus.subscribe(self._on_bus_event)
        self._restore_active_agent_access()

        self._stop = threading.Event()
        self.server = UnixSocketServer(self.gateway, self.paths.socket)
        # The loopback web endpoint (M11-T1) serves the *same* gateway: one API, two transports.
        self.web: LoopbackWebServer | None = (
            LoopbackWebServer(
                self.gateway,
                port=web_port,
                static_dir=web_static_dir(),
                info_path=self.paths.web_info,
            )
            if web_port is not None
            else None
        )

    def _intake_advise(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """Read-only intake advice: returns recorded run advice if present, else ledger preview."""
        raw_run = params.get("run_id")
        if raw_run not in (None, "") and str(raw_run) != "<run-id>":
            rid = RunId(str(raw_run))
            if self.daemon.bus.event_log.last_seq(rid) > 0:
                proj = self.daemon.bus.state_store.projections(rid)
                if proj.control.rsi_advice is not None:
                    return dict(proj.control.rsi_advice)
        learning = self.daemon.learning
        if learning is None:
            return {"task_category": "general", "items": [], "explore": False}
        return learning.advise_preview(params)

    def _check_active_environment_drift(self) -> int:
        learning = self.daemon.learning
        if learning is None:
            return 0
        harnesses: dict[str, str] = {}
        for hid, drv in self._drivers.items():
            desc = drv.capability_descriptor()
            harnesses[hid] = desc.harness_version
        return learning.check_environment_drift(active_harnesses=harnesses)

    def _plan_run(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """Resolve a run launch and list what this daemon can launch (plugins, harnesses)."""
        self._check_active_environment_drift()
        registry = self.daemon.plugin_registry
        intake_mode = str(params.get("intake_mode") or "fast").strip().lower()
        raw_run_id = str(params.get("run_id") or "<run-id>")
        aim = str(params.get("aim") or "")
        rsi_advice: Mapping[str, Any] | None = None
        if intake_mode != "off":
            if isinstance(params.get("rsi_advice"), Mapping):
                rsi_advice = dict(params["rsi_advice"])
            elif (
                raw_run_id != "<run-id>"
                and self.daemon.bus.event_log.last_seq(RunId(raw_run_id)) > 0
            ):
                proj = self.daemon.bus.state_store.projections(RunId(raw_run_id))
                if proj.control.rsi_advice is not None:
                    rsi_advice = dict(proj.control.rsi_advice)
            elif aim and self.daemon.learning is not None:
                rsi_advice = self.daemon.learning.advise_preview({"run_id": raw_run_id, "aim": aim})
        plan = plan_start(
            run_id=raw_run_id,
            aim=aim,
            working_dir=(str(params["working_dir"]) if params.get("working_dir") else None),
            config_text=(str(params["config_text"]) if params.get("config_text") else None),
            overrides=params.get("overrides") or {},
            intake_mode=intake_mode,
            rsi_advice=rsi_advice,
        )
        plan["choices"] = {
            "harnesses": sorted(self._harness_ids),
            "topologies": sorted(registry.ids_by_kind(PluginKind.TOPOLOGY)),
            "interactions": sorted(registry.ids_by_kind(PluginKind.INTERACTION)),
            "decisions": sorted(registry.ids_by_kind(PluginKind.DECISION)),
            "control_policies": sorted(registry.ids_by_kind(PluginKind.CONTROL_POLICY)),
            "evaluators": sorted(self._evaluator_ids),
            "permission_profiles": sorted(VALID_PERMISSION_PROFILES),
            # Where `swarmh new` would run when called next to this daemon's state directory.
            "default_working_dir": str(self.paths.state_dir.parent),
        }
        return plan

    def _rsi_portfolio(
        self, params: Mapping[str, Any], actor: Actor | None = None
    ) -> dict[str, Any]:
        """Read-only 3-tier MetaBenchPortfolio view with holdout quarantine redaction (M15)."""
        del params
        from swarmh.core.daemon.bench import load_meta_portfolio

        portfolio = load_meta_portfolio(self.paths.resolved_learning_home)
        actor_kind = actor.kind if actor is not None else ActorKind.USER
        return portfolio.to_dict(actor_kind=actor_kind)

    def _require_learning(self) -> Any:
        learning = self.daemon.learning
        if learning is None:
            msg = "learning service is not enabled on this daemon"
            raise ValueError(msg)
        return learning

    def _rsi_failure_clusters(
        self, params: Mapping[str, Any], actor: Actor | None = None
    ) -> dict[str, Any]:
        return dict(self._require_learning().failure_clusters(params, actor=actor))

    def _rsi_memory_lookup(
        self, params: Mapping[str, Any], actor: Actor | None = None
    ) -> dict[str, Any]:
        return dict(self._require_learning().memory_lookup(params, actor=actor))

    def _rsi_validate_genome(self, params: Mapping[str, Any]) -> dict[str, Any]:
        return dict(self._require_learning().validate_genome(params))

    def _rsi_status(self, params: Mapping[str, Any], actor: Actor | None = None) -> dict[str, Any]:
        return dict(self._require_learning().rsi_status(params, actor=actor))

    def _rsi_genomes(self, params: Mapping[str, Any], actor: Actor | None = None) -> dict[str, Any]:
        return dict(self._require_learning().rsi_genomes(params, actor=actor))

    def _rsi_verdicts(
        self, params: Mapping[str, Any], actor: Actor | None = None
    ) -> dict[str, Any]:
        return dict(self._require_learning().rsi_verdicts(params, actor=actor))

    def _rsi_frontier(
        self, params: Mapping[str, Any], actor: Actor | None = None
    ) -> dict[str, Any]:
        return dict(self._require_learning().rsi_frontier(params, actor=actor))

    def _rsi_rollback(self, params: Mapping[str, Any]) -> dict[str, Any]:
        return dict(self._require_learning().rsi_rollback(params))

    def _agent_brief(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """Read-only pulled phase contract for an agent (`agent.brief`, BACKLOG-1 §C)."""
        raw_run = params.get("run_id")
        if not raw_run:
            raise ValueError("missing required param 'run_id'")
        agent_id = str(params.get("agent_id") or "")
        return self.daemon.interaction_engine.brief_for(RunId(str(raw_run)), agent_id)

    def _pack_list(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """List discovered tool packs across bundled and state-dir roots (BACKLOG-1 §A)."""
        del params
        return {"packs": self.pack_store.list_packs()}

    def _pack_add(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """Install a pack from a local path or git URL into state_dir/packs (user-only)."""
        source = str(params.get("source") or "").strip()
        if not source:
            raise ValueError("missing required param 'source'")
        pack_id = str(params["pack_id"]).strip() if params.get("pack_id") else None
        try:
            return self.pack_store.add_pack(source, pack_id=pack_id)
        except PackError as exc:
            raise ValueError(str(exc)) from exc

    def _surface_doctor(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """Probe a harness's MCP/guidance surface (`swarmh doctor --surface`, BACKLOG-1 §G.7)."""
        harness = str(params.get("harness") or "").strip()
        if not harness:
            raise ValueError("missing required param 'harness'")
        live = bool(params.get("live", True))
        timeout_s = float(params.get("timeout_s", 35.0))
        return diagnose_surface(
            harness, state_dir=self.paths.state_dir, live=live, timeout_s=timeout_s
        )

    def _agents_probe(
        self, params: Mapping[str, Any], actor: Actor | None = None
    ) -> dict[str, Any]:
        """Non-blocking parallel responsiveness probe for a proposed or active roster (CORE-01)."""
        return self.probe_service.probe(params, actor=actor)

    def _telemetry_status(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """Read-only Neon telemetry sync status (`telemetry.status`, M12, ADR 0024)."""
        del params
        return self.telemetry.status()

    def _telemetry_configure(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """User-only Neon telemetry sync toggle/settings (`telemetry.configure`, M12)."""
        return self.telemetry.configure(params)

    def _telemetry_flush(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """User-only synchronous telemetry flush (`telemetry.flush`, M12)."""
        del params
        return self.telemetry.flush()

    def _front_ensure(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """User-only Front Agent ensure/launch (`front.ensure`, M13, ADR 0025)."""
        return self.front.ensure(params)

    def _front_status(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """Read-only Front Agent status (`front.status`, M13)."""
        del params
        return self.front.status()

    def _front_send(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """User-only message delivery to Front Agent (`front.send`, M13)."""
        return self.front.send(params)

    def _front_keys(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """User-only raw terminal key delivery to Front Agent (`front.keys`)."""
        return self.front.keys(params)

    def _front_interrupt(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """User-only interrupt signal to Front Agent (`front.interrupt`)."""
        del params
        return self.front.interrupt()

    def _front_read(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """Read-only Front Agent terminal & transcript read (`front.read`, M13)."""
        return self.front.read(params)

    def _front_stop(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """User-only Front Agent stop & surface cleanup (`front.stop`, M13)."""
        del params
        return self.front.stop()

    def _build_agent_surface(
        self,
        run_id: RunId,
        agent_id: str,
        params: Mapping[str, Any],
    ) -> AgentSurface | None:
        """Build a run-scoped `AgentSurface` for real harness drivers (BACKLOG-1 §A-§B)."""
        harness = str(params.get("harness") or "")
        driver = self._drivers.get(harness)
        if driver is None or isinstance(driver, FakeHarnessDriver):
            return None
        proj = self.daemon.bus.state_store.projections(run_id)
        raw_options = params.get("options")
        options = dict(raw_options) if isinstance(raw_options, Mapping) else {}
        cwd = str(options["cwd"]) if options.get("cwd") is not None else proj.run_state.working_dir
        peers = sorted({*proj.roster.agents.keys(), agent_id})
        inline_tools = options.get("tools") if isinstance(options.get("tools"), Mapping) else None
        raw_pack_ids = options.get("packs")
        if raw_pack_ids is None:
            pol_cfg = proj.control.control_policy_config
            surf_cfg = pol_cfg.get("surface_config") if isinstance(pol_cfg, Mapping) else None
            if isinstance(surf_cfg, Mapping) and isinstance(
                surf_cfg.get("pack_ids"), (list, tuple)
            ):
                raw_pack_ids = surf_cfg["pack_ids"]
        pack_ids = (
            [str(p) for p in raw_pack_ids] if isinstance(raw_pack_ids, (list, tuple)) else None
        )
        raw_continuation = params.get("continuation")
        raw_task_prompt = options.get("task_prompt")
        task = (
            str(raw_continuation)
            if raw_continuation is not None
            else (
                str(raw_task_prompt)
                if raw_task_prompt is not None and str(raw_task_prompt).strip()
                else proj.run_state.aim
            )
        )
        surface, _warnings = self.pack_store.build_surface(
            run_id=str(run_id),
            agent_id=agent_id,
            peers=peers,
            cwd=cwd,
            task=task,
            inline_tools=inline_tools,
            pack_ids=pack_ids,
        )
        return surface

    def _agent_spawn_env(self, run_id: RunId, agent_id: str) -> dict[str, str]:
        """Mint/load a 0600 swarm_agent token and bind it on ControlGateway (ADR 0022)."""
        rel_token = f"agents/{_safe_token_stem(agent_id)}.token"
        token = read_or_create_token(self.paths.tokens / rel_token)
        actor = Actor(kind=ActorKind.SWARM_AGENT, id=agent_id)
        if self._gateway_ready is not None:
            self._gateway_ready.register_principal(token, actor)
        else:
            self._pending_agent_principals[token] = actor
        bin_dir = str(Path(sys.executable).parent)
        base_path = os.environ.get("PATH", "")
        path_parts = base_path.split(os.pathsep) if base_path else []
        merged_path = (
            base_path
            if path_parts[:1] == [bin_dir]
            else (f"{bin_dir}{os.pathsep}{base_path}" if base_path else bin_dir)
        )
        return {
            "PATH": merged_path,
            "SWARMH_STATE_DIR": str(self.paths.state_dir),
            "SWARMH_AUTH_FILE": rel_token,
            "SWARMH_TOKEN": rel_token,
            "SWARMH_RUN_ID": str(run_id),
            "SWARMH_AGENT_ID": agent_id,
        }

    def _on_session_spawned(self, run_id: RunId, agent_id: str, session_id: str) -> None:
        with self.gateway.runtime_lock, contextlib.suppress(Exception):
            self.daemon.agent_manager.ingest_session_event(
                SessionEvent(
                    seq=0,
                    session_id=session_id,
                    kind=SessionEventKind.CREATED,
                    run_id=run_id,
                    state=SessionState.STARTING,
                ),
                agent_id=agent_id,
            )
        if self._session_pump is not None:
            self._session_pump.ensure_run(run_id)

    def _on_gateway_activity(self) -> None:
        with self._activity_lock:
            self._last_activity_monotonic = time.monotonic()
        self.daemon.scheduler.wake()

    def _on_bus_event(self, event: Event) -> None:
        with self._activity_lock:
            self._last_activity_monotonic = time.monotonic()
        if event.type == "run.terminated" and self._session_pump is not None:
            self._session_pump.stop_run(event.run_id)

    def _restore_active_agent_access(self) -> None:
        """Re-register tokens and live session subscriptions for active runs on boot."""
        report = self.daemon.last_startup_report
        if report is None:
            return
        for run_id in report.active_run_ids:
            proj = self.daemon.bus.state_store.projections(run_id)
            if proj.roster.agents:
                for agent_id in proj.roster.agents:
                    self._agent_spawn_env(run_id, agent_id)
                if self._session_pump is not None:
                    self._session_pump.ensure_run(run_id)

    def _has_active_runs(self) -> bool:
        with self.gateway.runtime_lock:
            for run_id in self.daemon.bus.event_log.run_ids():
                status = self.daemon.bus.state_store.projections(run_id).run_state.status
                if status in _ACTIVE_RUN_STATUSES:
                    return True
        return False

    def _is_idle_now(self) -> bool:
        if self.gateway.active_connection_count() > 0:
            return False
        if self.front.is_running():
            return False
        return not self._has_active_runs()

    def _last_activity_ts(self) -> float:
        with self._activity_lock:
            local_ts = self._last_activity_monotonic
        return max(local_ts, self.gateway.last_activity_monotonic())

    def _seconds_until_idle_shutdown(self) -> float | None:
        if self._idle_timeout is None:
            return None
        if not self._is_idle_now():
            return None
        elapsed = time.monotonic() - self._last_activity_ts()
        return max(0.0, self._idle_timeout - elapsed)

    def _register_daemon(self) -> None:
        prune_stale_daemon_records(self.paths.daemons)
        register_daemon_record(
            self.paths.daemon_registry_file,
            {
                "pid": os.getpid(),
                "state_dir": str(self.paths.state_dir),
                "socket": str(self.paths.socket),
                "web_url": self.web.url if self.web is not None else None,
                "started_at_ms": int(time.time() * 1000),
                "idle_timeout": self._idle_timeout,
            },
        )

    def _unregister_daemon(self) -> None:
        unregister_daemon_record(self.paths.daemon_registry_file, pid=os.getpid())

    def start(self) -> LocalSwarmd:
        self.server.start()
        if self.web is not None:
            self.web.start()
        self._register_daemon()
        return self

    def run_until_stopped(self) -> None:
        """Fire due kernel timers with zero idle polling (and honor optional idle_timeout)."""
        scheduler = self.daemon.scheduler
        while not self._stop.is_set():
            idle_wait = self._seconds_until_idle_shutdown()
            if idle_wait is not None and idle_wait <= 0.0:
                if self.telemetry.enabled:
                    with contextlib.suppress(Exception):
                        self.telemetry.flush()
                self.stop()
                break
            scheduler.wait_until_due_or_wakeup(max_wait_seconds=idle_wait)
            if self._stop.is_set():
                break
            with self.gateway.runtime_lock:
                try:
                    scheduler.tick()
                except Exception as exc:
                    print(
                        f"swarmhd: scheduler tick error (continuing): {type(exc).__name__}: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )

    def stop(self) -> None:
        self._stop.set()
        self.daemon.scheduler.wake()

    def close(self) -> None:
        self._stop.set()
        self.daemon.scheduler.wake()
        self._unregister_daemon()
        self._unsubscribe_pump()
        if self._session_pump is not None:
            self._session_pump.close()
        if self.web is not None:
            self.web.close()
        self.server.close()
        self.gateway.close()
        self.front.close()
        self.telemetry.close()
        self.daemon.close()
        if self._owns_session_port:
            close_fn = getattr(self._session_port, "close", None)
            if callable(close_fn):
                with contextlib.suppress(Exception):
                    close_fn()
        self.storage.close()
        self.ledger.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="swarmhd", description="Swarm Harness daemon")
    parser.add_argument("--state-dir", default=os.environ.get("SWARMH_STATE_DIR", ".swarmh"))
    parser.add_argument(
        "--learning-home",
        default=None,
        help="global learning home directory (default: $SWARMH_LEARNING_HOME / XDG data dir)",
    )
    parser.add_argument(
        "--neon-sync",
        choices=("on", "off"),
        default=None,
        help="override cloud Neon telemetry sync ('on' or 'off')",
    )
    parser.add_argument("--session", choices=("hc", "fake"), default="hc")
    parser.add_argument("--hc-binary", default="hc")
    parser.add_argument(
        "--require-preflight",
        action="store_true",
        help="require preflight health checks before spawning agents",
    )
    parser.add_argument(
        "--web-port",
        type=int,
        default=_env_port(os.environ.get("SWARMH_WEB_PORT")),
        help="also serve the web cockpit + WebSocket API on 127.0.0.1:PORT (0 = any free port)",
    )
    parser.add_argument(
        "--idle-timeout",
        type=float,
        default=_env_float(os.environ.get("SWARMH_IDLE_TIMEOUT_SECONDS")),
        help="exit cleanly after N idle seconds with 0 active runs/clients/front (0 disables)",
    )
    args = parser.parse_args(argv)

    swarmhd = LocalSwarmd(
        args.state_dir,
        learning_home=args.learning_home,
        session=args.session,
        hc_binary=args.hc_binary,
        require_preflight=args.require_preflight,
        web_port=args.web_port,
        neon_sync=parse_neon_sync_flag(args.neon_sync),
        idle_timeout=args.idle_timeout,
    )

    def _graceful(_sig: int, _frame: FrameType | None) -> None:
        swarmhd.stop()

    signal.signal(signal.SIGTERM, _graceful)
    signal.signal(signal.SIGINT, _graceful)
    swarmhd.start()
    print(f"swarmhd listening on {swarmhd.paths.socket}", file=sys.stderr, flush=True)
    if swarmhd.web is not None:
        print(f"swarmhd web endpoint on {swarmhd.web.url}", file=sys.stderr, flush=True)
    try:
        swarmhd.run_until_stopped()
    finally:
        swarmhd.close()
    return 0


def _env_port(raw: str | None) -> int | None:
    return int(raw) if raw not in (None, "") else None


def _env_float(raw: str | None) -> float | None:
    return float(raw) if raw not in (None, "") else None


__all__ = ["DaemonPaths", "LocalSwarmd", "ensure_tokens", "main", "web_static_dir"]
