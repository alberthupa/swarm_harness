"""`hc`-hosted Front Agent (Mode B concierge) service for swarmhd (M13, ADR 0025).

Runs a conversational Front Agent inside `SessionPort` (`hc` in production, `FakeSessionAdapter`
in tests) authenticated strictly with `operator.token` (`ActorKind.OPERATOR`) over
`swarmh-front-mcp` (bundled `front_concierge` pack).

Default pairing & automatic fallback (locked design decision §1.1):
- Primary:  `agy` / `neon` (`gemini-4-neon-medium`) at `medium` effort
- Fallback: `opencode` / `openrouter/~deepseek/deepseek-flash-latest`

Automatic fallback triggers when `agy` is missing/unhealthy on preflight, fails to spawn, or
hits a provider limit (`QUOTA_EXHAUSTED`, `RATE_LIMIT`, `MODEL_UNAVAILABLE`) on send.
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from swarmh.adapters.harness_fake import FakeHarnessDriver
from swarmh.adapters.surface import BUILTIN_FRONT_PACK, PackStore, cleanup_surface_dir
from swarmh.core.domain import (
    LABEL_SWARM_AGENT,
    LABEL_SWARM_HARNESS,
    LABEL_SWARM_RUN,
    AgentSurface,
    HarnessDriverError,
    HarnessDriverPort,
    HarnessLaunchRequest,
    HealthCheckerPort,
    HealthVerdict,
    PreflightRequest,
    RunId,
    SessionBlockedError,
    SessionError,
    SessionPort,
    SessionState,
    TrustLease,
    classify_preflight,
)

FRONT_RUN_ID = RunId("__front__")
FRONT_AGENT_ID = "front"
FRONT_PRIMARY_HARNESS = "agy"
FRONT_PRIMARY_MODEL = "neon"
FRONT_PRIMARY_EFFORT = "medium"
FRONT_FALLBACK_HARNESS = "opencode"
FRONT_FALLBACK_MODEL = "openrouter/~deepseek/deepseek-flash-latest"
FRONT_FALLBACK_EFFORT: str | None = None

_LIMIT_TOKENS: tuple[str, ...] = (
    "quota_exhausted",
    "rate_limit",
    "model_unavailable",
    "quota exceeded",
    "rate limit",
    "429",
)
_INACTIVE_SESSION_STATES: frozenset[SessionState] = frozenset(
    {SessionState.EXITED, SessionState.LOST, SessionState.REMOVED, SessionState.ERROR}
)
_MAX_MESSAGES = 200


@dataclass(frozen=True, slots=True)
class FrontPairing:
    harness: str
    model: str
    effort: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"harness": self.harness, "model": self.model, "effort": self.effort}


PRIMARY_PAIRING = FrontPairing(
    harness=FRONT_PRIMARY_HARNESS,
    model=FRONT_PRIMARY_MODEL,
    effort=FRONT_PRIMARY_EFFORT,
)
FALLBACK_PAIRING = FrontPairing(
    harness=FRONT_FALLBACK_HARNESS,
    model=FRONT_FALLBACK_MODEL,
    effort=FRONT_FALLBACK_EFFORT,
)


def _is_limit_error(text: str) -> bool:
    low = text.lower()
    return any(tok in low for tok in _LIMIT_TOKENS)


class FrontAgentService:
    """Manages one operator-authenticated Front Agent session hosted by `SessionPort`."""

    def __init__(
        self,
        *,
        state_dir: Path,
        session_port: SessionPort,
        drivers: Mapping[str, HarnessDriverPort],
        pack_store: PackStore,
        health_checkers: Mapping[str, HealthCheckerPort] | None = None,
        working_dir: str | None = None,
        hc_binary: str = "hc",
        probe_preflight: bool = True,
    ) -> None:
        self._state_dir = state_dir.resolve()
        self._session_port = session_port
        self._drivers = dict(drivers)
        self._pack_store = pack_store
        self._health_checkers = dict(health_checkers or {})
        self._working_dir = working_dir or str(self._state_dir.parent)
        self._hc_binary = hc_binary
        self._probe_preflight = probe_preflight

        self._lock = threading.RLock()
        self._session_id: str | None = None
        self._active_pairing: FrontPairing | None = None
        self._resolved_model: str | None = None
        self._resolved_effort: str | None = None
        self._fallback_used = False
        self._fallback_reason: str | None = None
        self._focus_run_id: str | None = None
        self._trust_lease: TrustLease | None = None
        self._trust_driver: HarnessDriverPort | None = None
        self._surface_dir = str(self._state_dir / "front" / "surface")
        self._messages: list[dict[str, Any]] = []

    @property
    def surface_dir(self) -> str:
        return self._surface_dir

    def is_running(self) -> bool:
        """Return True iff the Front Agent currently owns a live non-terminal session."""
        with self._lock:
            sid = self._session_id
            if sid is None:
                return False
            try:
                st = self._session_port.status(sid)
            except Exception:
                return False
            return st.state not in _INACTIVE_SESSION_STATES

    def _front_env(self) -> dict[str, str]:
        """Strictly operator-scoped environment (`operator.token`, never `user.token`)."""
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
            "SWARMH_STATE_DIR": str(self._state_dir),
            "SWARMH_AUTH_FILE": "operator.token",
            "SWARMH_TOKEN": "operator.token",
        }

    def _preflight_pairing(self, pairing: FrontPairing, cwd: str) -> tuple[bool, str | None]:
        driver = self._drivers.get(pairing.harness)
        if driver is None:
            return False, f"harness driver '{pairing.harness}' is not registered"
        checker = self._health_checkers.get(pairing.harness)
        if checker is None or not self._probe_preflight:
            return True, None
        try:
            report = checker.preflight(
                PreflightRequest(
                    run_id=FRONT_RUN_ID,
                    check_id=f"front-{pairing.harness}",
                    harness=pairing.harness,
                    model=pairing.model,
                    working_dir=cwd,
                    effort=pairing.effort,
                )
            )
        except Exception as exc:
            return False, f"preflight error for {pairing.harness}: {type(exc).__name__}: {exc}"
        if classify_preflight(report) is HealthVerdict.UNHEALTHY:
            parts = [
                f"{item.name}:{item.detail or item.status.value}"
                for item in report.items
                if item.status.value == "fail"
            ]
            if report.probe is not None and report.probe.attempted and not report.probe.responded:
                parts.append(f"probe:{report.probe.detail or 'no response'}")
            reasons = "; ".join(parts)
            return False, f"preflight unhealthy for {pairing.harness}: {reasons or 'unhealthy'}"
        return True, None

    def _build_surface(self, driver: HarnessDriverPort, cwd: str, task: str) -> AgentSurface | None:
        if isinstance(driver, FakeHarnessDriver):
            return None
        surface, _warnings = self._pack_store.build_surface(
            run_id=str(FRONT_RUN_ID),
            agent_id=FRONT_AGENT_ID,
            peers=(FRONT_AGENT_ID,),
            cwd=cwd,
            task=task,
            pack_ids=(BUILTIN_FRONT_PACK,),
            include_default_participant=False,
            surface_dir=self._surface_dir,
        )
        return surface

    def _cleanup_active_locked(self) -> None:
        sid = self._session_id
        self._session_id = None
        if sid is not None:
            with contextlib.suppress(Exception):
                self._session_port.stop(sid, remove=True)
        if self._trust_lease is not None and self._trust_driver is not None:
            with contextlib.suppress(Exception):
                self._trust_driver.teardown_trust(self._trust_lease)
        self._trust_lease = None
        self._trust_driver = None
        cleanup_surface_dir(self._surface_dir)

    def _spawn_pairing_locked(
        self,
        pairing: FrontPairing,
        *,
        cwd: str,
        focus_run_id: str | None,
    ) -> str:
        driver = self._drivers.get(pairing.harness)
        if driver is None:
            raise HarnessDriverError(f"harness '{pairing.harness}' is not available")
        focus_note = f" Current focus run: {focus_run_id}." if focus_run_id else ""
        task_prompt = (
            "You are the Swarm Harness Front Agent (operator-scoped). "
            "Your MCP tools are provided by the 'swarmh_swarmh_front' (swarmh-front-mcp) server; "
            "they may be lazy-loaded/deferred in your harness, so load or call them directly "
            "(e.g. runs_list, ledger_advise, run_plan, run_create_preview, confirm_preview) "
            "instead of assuming they are unavailable. "
            f"Always preview before calling confirm_preview.{focus_note}"
        )
        surface = self._build_surface(driver, cwd, task_prompt)
        env = self._front_env()
        labels = {
            LABEL_SWARM_RUN: str(FRONT_RUN_ID),
            LABEL_SWARM_AGENT: FRONT_AGENT_ID,
            LABEL_SWARM_HARNESS: pairing.harness,
        }
        plan = driver.resolve_launch(
            HarnessLaunchRequest(
                run_id=FRONT_RUN_ID,
                agent_id=FRONT_AGENT_ID,
                model=pairing.model,
                effort=pairing.effort,
                cwd=cwd,
                env=env,
                permission_profile="auto_workspace",
                task_prompt=task_prompt,
                surface=surface,
                labels=labels,
                name="swarmh-front",
            )
        )
        lease: TrustLease | None = None
        try:
            lease = driver.setup_trust(
                run_id=FRONT_RUN_ID,
                agent_id=FRONT_AGENT_ID,
                workspace_path=cwd,
            )
            session_id = self._session_port.spawn(plan.spawn_spec)
        except Exception:
            if lease is not None:
                with contextlib.suppress(Exception):
                    driver.teardown_trust(lease)
            cleanup_surface_dir(self._surface_dir)
            raise

        self._session_id = session_id
        self._active_pairing = pairing
        self._resolved_model = plan.resolved_settings.resolved_model
        self._resolved_effort = plan.resolved_settings.resolved_effort
        self._trust_lease = lease
        self._trust_driver = driver
        return session_id

    def _session_alive_locked(
        self,
    ) -> tuple[bool, SessionState | None, str | None, str | None]:
        if self._session_id is None:
            return False, None, None, None
        try:
            st = self._session_port.status(self._session_id)
        except Exception:
            return False, None, None, None
        alive = st.state not in _INACTIVE_SESSION_STATES
        return alive, st.state, st.reason or st.message, st.blocked_kind

    def _append_message_locked(self, role: str, text: str) -> None:
        self._messages.append(
            {
                "role": role,
                "text": text,
                "timestamp_ms": int(time.time() * 1000),
            }
        )
        if len(self._messages) > _MAX_MESSAGES:
            del self._messages[: len(self._messages) - _MAX_MESSAGES]

    # -- public wire API -------------------------------------------------------------------

    def ensure(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        p = dict(params or {})
        raw_run = p.get("run_id")
        focus_run = str(raw_run).strip() if raw_run not in (None, "") else None
        raw_cwd = p.get("working_dir")
        cwd = str(Path(str(raw_cwd)).resolve()) if raw_cwd not in (None, "") else self._working_dir
        req_harness = str(p["harness"]).strip() if p.get("harness") not in (None, "") else None
        req_model = str(p["model"]).strip() if p.get("model") not in (None, "") else None
        req_effort = str(p["effort"]).strip() if p.get("effort") not in (None, "") else None
        restart = bool(p.get("restart", False))
        clear_messages = bool(p.get("clear_messages", False))

        with self._lock:
            if clear_messages:
                self._messages.clear()
            if focus_run is not None:
                self._focus_run_id = focus_run
            alive, _state, _reason, _blocked = self._session_alive_locked()
            if alive and not restart and req_harness is None and req_model is None:
                return self.status()
            if alive:
                self._cleanup_active_locked()

            if req_harness is not None:
                primary = FrontPairing(
                    harness=req_harness,
                    model=req_model or "default",
                    effort=req_effort,
                )
                candidates = [primary]
                if req_harness == FRONT_PRIMARY_HARNESS:
                    candidates.append(FALLBACK_PAIRING)
            else:
                primary = FrontPairing(
                    harness=PRIMARY_PAIRING.harness,
                    model=req_model or PRIMARY_PAIRING.model,
                    effort=req_effort if req_effort is not None else PRIMARY_PAIRING.effort,
                )
                candidates = [primary, FALLBACK_PAIRING]

            last_err: str | None = None
            self._fallback_used = False
            self._fallback_reason = None

            for idx, pairing in enumerate(candidates):
                ok, reason = self._preflight_pairing(pairing, cwd)
                if not ok:
                    last_err = reason
                    if idx == 0 and len(candidates) > 1:
                        self._fallback_used = True
                        self._fallback_reason = reason
                    continue
                try:
                    self._spawn_pairing_locked(pairing, cwd=cwd, focus_run_id=self._focus_run_id)
                    if idx > 0:
                        self._fallback_used = True
                        self._fallback_reason = last_err or "primary pairing unavailable"
                    return self.status()
                except (HarnessDriverError, SessionError, OSError) as exc:
                    last_err = f"{type(exc).__name__}: {exc}"
                    if idx == 0 and len(candidates) > 1:
                        self._fallback_used = True
                        self._fallback_reason = last_err
                    continue

            msg = f"could not launch Front Agent: {last_err or 'no healthy pairing available'}"
            raise ValueError(msg)

    def send(self, params: Mapping[str, Any]) -> dict[str, Any]:
        text = str(params.get("text") or "").strip()
        if not text:
            raise ValueError("front.send requires non-empty 'text'")
        run_id = params.get("run_id")
        force = bool(params.get("force", False))
        wait_until_idle = bool(params.get("wait_until_idle", False))
        with self._lock:
            if run_id not in (None, ""):
                self._focus_run_id = str(run_id).strip()
            alive, _state, reason, _blocked = self._session_alive_locked()
            if not alive:
                self.ensure({"run_id": self._focus_run_id})
            elif (
                reason
                and _is_limit_error(reason)
                and self._active_pairing is not None
                and self._active_pairing.harness == FRONT_PRIMARY_HARNESS
            ):
                self._switch_to_fallback_locked(reason)

            assert self._session_id is not None
            try:
                receipt = self._session_port.send(
                    self._session_id,
                    text,
                    wait_until_idle=wait_until_idle,
                    force=force,
                )
            except SessionBlockedError as exc:
                raise ValueError(
                    "Front Agent is waiting on an interactive prompt (blocked); "
                    "press Enter or use the terminal keys to respond."
                ) from exc
            except (SessionError, OSError) as exc:
                err_text = str(exc)
                if (
                    self._active_pairing is not None
                    and self._active_pairing.harness == FRONT_PRIMARY_HARNESS
                    and (_is_limit_error(err_text) or isinstance(exc, SessionError))
                ):
                    self._switch_to_fallback_locked(err_text)
                    assert self._session_id is not None
                    receipt = self._session_port.send(
                        self._session_id,
                        text,
                        wait_until_idle=wait_until_idle,
                        force=force,
                    )
                else:
                    raise ValueError(f"front.send failed: {exc}") from exc

            # Check if session immediately transitioned to an error/limit state.
            _alive_after, _state_after, reason_after, _blocked_after = self._session_alive_locked()
            if (
                reason_after
                and _is_limit_error(reason_after)
                and self._active_pairing is not None
                and self._active_pairing.harness == FRONT_PRIMARY_HARNESS
            ):
                self._switch_to_fallback_locked(reason_after)
                assert self._session_id is not None
                receipt = self._session_port.send(
                    self._session_id,
                    text,
                    wait_until_idle=wait_until_idle,
                    force=force,
                )

            self._append_message_locked("user", text)
            return {
                "sent": True,
                "receipt": receipt.to_dict(),
                "status": self.status(),
            }

    def keys(self, params: Mapping[str, Any]) -> dict[str, Any]:
        raw_keys = params.get("keys")
        if raw_keys is None and params.get("key") is not None:
            raw_keys = [params["key"]]
        if isinstance(raw_keys, str):
            raw_keys = [raw_keys]
        if not isinstance(raw_keys, (list, tuple)):
            raise ValueError("front.keys requires non-empty 'keys' list")
        key_list = [str(k) for k in raw_keys if str(k)]
        if not key_list:
            raise ValueError("front.keys requires non-empty 'keys' list")
        with self._lock:
            alive, _state, _reason, _blocked = self._session_alive_locked()
            if not alive or self._session_id is None:
                raise ValueError("Front Agent is not running")
            try:
                res = self._session_port.send_keys(self._session_id, key_list)
            except (SessionError, OSError) as exc:
                raise ValueError(f"front.keys failed: {exc}") from exc
            return {
                "sent": True,
                "keys": key_list,
                "result": dict(res),
                "status": self.status(),
            }

    def interrupt(self) -> dict[str, Any]:
        with self._lock:
            alive, _state, _reason, _blocked = self._session_alive_locked()
            if not alive or self._session_id is None:
                raise ValueError("Front Agent is not running")
            try:
                res = self._session_port.interrupt(self._session_id)
            except (SessionError, OSError) as exc:
                raise ValueError(f"front.interrupt failed: {exc}") from exc
            return {
                "interrupted": True,
                "result": res.to_dict(),
                "status": self.status(),
            }

    def _switch_to_fallback_locked(self, reason: str) -> None:
        self._cleanup_active_locked()
        self._fallback_used = True
        self._fallback_reason = reason
        self._spawn_pairing_locked(
            FALLBACK_PAIRING,
            cwd=self._working_dir,
            focus_run_id=self._focus_run_id,
        )

    def read(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        p = dict(params or {})
        lines = int(p.get("lines", 120) or 120)
        with self._lock:
            output = ""
            if self._session_id is not None:
                with contextlib.suppress(Exception):
                    output = self._session_port.read(self._session_id, tail_lines=lines)
            return {
                "output": output,
                "messages": list(self._messages),
                "status": self.status(),
            }

    def status(self) -> dict[str, Any]:
        with self._lock:
            alive, state, reason, blocked_kind = self._session_alive_locked()
            sid = self._session_id if alive else None
            return {
                "running": alive,
                "session_id": sid,
                "state": state.value if state is not None else "stopped",
                "reason": reason,
                "blocked_kind": blocked_kind,
                "actor": {"kind": "operator", "id": "operator"},
                "harness": self._active_pairing.harness if self._active_pairing else None,
                "model": self._resolved_model
                or (self._active_pairing.model if self._active_pairing else None),
                "effort": self._resolved_effort
                or (self._active_pairing.effort if self._active_pairing else None),
                "primary_pairing": PRIMARY_PAIRING.to_dict(),
                "fallback_pairing": FALLBACK_PAIRING.to_dict(),
                "fallback_used": self._fallback_used,
                "fallback_reason": self._fallback_reason,
                "focus_run_id": self._focus_run_id,
                "surface_dir": self._surface_dir,
                "attach_command": ([self._hc_binary, "attach", sid] if sid is not None else None),
                "messages": list(self._messages),
            }

    def stop(self) -> dict[str, Any]:
        with self._lock:
            was_running = self._session_id is not None
            self._cleanup_active_locked()
            return {"stopped": True, "was_running": was_running, "status": self.status()}

    def close(self) -> None:
        with self._lock:
            self._cleanup_active_locked()


__all__ = [
    "FALLBACK_PAIRING",
    "FRONT_AGENT_ID",
    "FRONT_FALLBACK_EFFORT",
    "FRONT_FALLBACK_HARNESS",
    "FRONT_FALLBACK_MODEL",
    "FRONT_PRIMARY_EFFORT",
    "FRONT_PRIMARY_HARNESS",
    "FRONT_PRIMARY_MODEL",
    "FRONT_RUN_ID",
    "PRIMARY_PAIRING",
    "FrontAgentService",
    "FrontPairing",
]
