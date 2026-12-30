"""Non-blocking parallel pre-run agent responsiveness probe service (CORE-01).

Probes distinct `(harness, model, effort, working_dir, options)` pairings concurrently with
bounded timeouts, executing outside `ControlGateway._runtime_lock` so concurrent RPCs
(`front.read`, `runs.list`, `events.read`, Web UI polling) never stall.
"""

from __future__ import annotations

import concurrent.futures
import itertools
import json
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from swarmh.core.domain import (
    Actor,
    ActorKind,
    CheckStatus,
    HarnessDriverError,
    HarnessDriverPort,
    HarnessLaunchRequest,
    HealthCheckerPort,
    PreflightReport,
    PreflightRequest,
    RunId,
)
from swarmh.core.kernel import CommandBus

PROBE_RUN_ID = RunId("__probe__")
DEFAULT_PROBE_TIMEOUT_S = 30.0
MIN_PROBE_TIMEOUT_S = 1.0
MAX_PROBE_TIMEOUT_S = 120.0
DEFAULT_DEGRADED_LATENCY_MS = 15_000
_MAX_PROBE_WORKERS = 8

_STATIC_FAIL_TO_ERROR_KIND: Mapping[str, str] = {
    "binary": "missing_binary",
    "model_prefix": "invalid_model_prefix",
    "launch_resolution": "invalid_config",
    "credentials": "auth_error",
    "working_dir": "invalid_working_dir",
}


@dataclass(frozen=True, slots=True)
class _AgentProbeTarget:
    agent_id: str
    harness: str
    requested_model: str | None
    requested_effort: str | None
    working_dir: str | None
    options: Mapping[str, Any]

    def pairing_key(self) -> tuple[str, str, str, str, str]:
        canonical_opts = json.dumps(
            dict(self.options), sort_keys=True, separators=(",", ":"), default=str
        )
        return (
            self.harness,
            self.requested_model or "",
            self.requested_effort or "",
            self.working_dir or "",
            canonical_opts,
        )


def _clamp_timeout(raw: Any) -> float:
    if raw is None:
        return DEFAULT_PROBE_TIMEOUT_S
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError("'timeout_s' must be a number")
    val = float(raw)
    if val <= 0:
        raise ValueError("'timeout_s' must be positive")
    return max(MIN_PROBE_TIMEOUT_S, min(MAX_PROBE_TIMEOUT_S, val))


def _clamp_degraded_ms(raw: Any, timeout_s: float) -> int:
    if raw is None:
        return min(DEFAULT_DEGRADED_LATENCY_MS, max(1000, int(timeout_s * 700)))
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or float(raw) <= 0:
        raise ValueError("'degraded_latency_ms' must be a positive number")
    return int(raw)


def _normalize_agent_entry(
    raw: Any,
    index: int,
    fallback_working_dir: str | None,
) -> _AgentProbeTarget:
    if not isinstance(raw, Mapping):
        raise ValueError(f"agents[{index}] must be an object")
    harness = str(raw.get("harness") or "").strip()
    if not harness:
        raise ValueError(f"agents[{index}] is missing required field 'harness'")
    agent_id = str(raw.get("agent_id") or f"{harness}-{index + 1}").strip()
    raw_model = raw.get("model")
    model = str(raw_model).strip() if raw_model not in (None, "") else None
    raw_effort = raw.get("effort")
    effort = str(raw_effort).strip() if raw_effort not in (None, "") else None
    raw_wd = raw.get("working_dir")
    wd = str(raw_wd).strip() if raw_wd not in (None, "") else fallback_working_dir
    raw_opts = raw.get("options")
    options: dict[str, Any] = dict(raw_opts) if isinstance(raw_opts, Mapping) else {}
    return _AgentProbeTarget(
        agent_id=agent_id,
        harness=harness,
        requested_model=model,
        requested_effort=effort,
        working_dir=wd,
        options=options,
    )


def _first_fail_error_kind(report: PreflightReport) -> tuple[str, str]:
    failed = [item for item in report.items if item.status is CheckStatus.FAIL]
    if not failed:
        return "static_check_failed", "preflight failed"
    first = failed[0]
    kind = _STATIC_FAIL_TO_ERROR_KIND.get(first.name, "static_check_failed")
    parts = [f"{item.name}: {item.detail or item.status.value}" for item in failed]
    return kind, "; ".join(parts)


class AgentProbeService:
    """Read-only, parallel, bounded-timeout preflight probe over distinct agent pairings."""

    def __init__(
        self,
        *,
        drivers: Mapping[str, HarnessDriverPort],
        health_checkers: Mapping[str, HealthCheckerPort],
        bus: CommandBus,
        runtime_lock: threading.RLock,
        default_working_dir: str,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._drivers = dict(drivers)
        self._health_checkers = dict(health_checkers)
        self._bus = bus
        self._runtime_lock = runtime_lock
        self._default_working_dir = default_working_dir
        self._monotonic = monotonic
        self._check_seq = itertools.count(1)

    def _targets_from_run(
        self,
        run_id: str,
        actor: Actor | None,
        fallback_working_dir: str | None,
    ) -> list[_AgentProbeTarget]:
        if (
            actor is not None
            and actor.kind in {ActorKind.SWARM_AGENT, ActorKind.OPERATOR}
            and run_id.startswith("holdout_")
        ):
            raise ValueError("quarantined holdout run details are redacted for non-user actors")
        rid = RunId(run_id)
        with self._runtime_lock:
            self._bus.ensure_hydrated(rid)
            if self._bus.event_log.last_seq(rid) == 0:
                raise ValueError(f"unknown run '{run_id}'")
            proj = self._bus.state_store.projections(rid)
            run_wd = fallback_working_dir or proj.run_state.working_dir or self._default_working_dir
            raw_specs: list[Mapping[str, Any]] = []
            if proj.roster.agents:
                for aid, entry in sorted(proj.roster.agents.items()):
                    agent_wd = (
                        entry.resolved_settings.cwd
                        if entry.resolved_settings is not None and entry.resolved_settings.cwd
                        else (entry.options.get("cwd") or run_wd)
                    )
                    raw_specs.append(
                        {
                            "agent_id": aid,
                            "harness": entry.harness,
                            "model": entry.model,
                            "effort": entry.effort,
                            "working_dir": agent_wd,
                            "options": dict(entry.options),
                        }
                    )
            else:
                chosen = None
                if proj.control.approved_config_revision is not None:
                    for rev in proj.control.configs:
                        if rev.revision == proj.control.approved_config_revision:
                            chosen = rev
                            break
                if chosen is None:
                    chosen = proj.control.latest_config
                if chosen is not None and chosen.agents:
                    for spec in chosen.agents:
                        raw_specs.append(dict(spec))
        if not raw_specs:
            raise ValueError(f"run '{run_id}' has no configured or active agents to probe")
        return [_normalize_agent_entry(spec, idx, run_wd) for idx, spec in enumerate(raw_specs)]

    def _probe_single_pairing(
        self,
        target: _AgentProbeTarget,
        *,
        live: bool,
        timeout_s: float,
        degraded_latency_ms: int,
    ) -> dict[str, Any]:
        start = self._monotonic()
        driver = self._drivers.get(target.harness)
        checker = self._health_checkers.get(target.harness)
        requested_model = target.requested_model or "default"

        if driver is None or checker is None:
            known = sorted(self._drivers)
            return {
                "harness": target.harness,
                "harness_version": None,
                "requested_model": requested_model,
                "resolved_model": None,
                "requested_effort": target.requested_effort,
                "resolved_effort": None,
                "working_dir": target.working_dir,
                "verdict": "unreachable",
                "probe_attempted": False,
                "latency_ms": 0,
                "error_kind": "unknown_harness",
                "detail": f"harness '{target.harness}' is not registered (available: {known})",
                "missing_capabilities": [],
                "checks": [
                    {
                        "name": "harness",
                        "status": CheckStatus.FAIL.value,
                        "detail": f"unknown harness '{target.harness}'",
                    }
                ],
            }

        desc = driver.capability_descriptor()
        check_id = f"probe_{next(self._check_seq):06d}"
        resolved_model: str | None = None
        resolved_effort: str | None = target.requested_effort

        try:
            plan = driver.resolve_launch(
                HarnessLaunchRequest(
                    run_id=PROBE_RUN_ID,
                    agent_id=f"probe-{check_id}",
                    model=target.requested_model,
                    effort=target.requested_effort,
                    cwd=target.working_dir,
                    permission_profile=str(target.options.get("permission_profile") or "default"),
                    extra_options=target.options,
                )
            )
            resolved_model = plan.resolved_settings.resolved_model
            resolved_effort = plan.resolved_settings.resolved_effort
        except (HarnessDriverError, ValueError, TypeError) as exc:
            elapsed_ms = round((self._monotonic() - start) * 1000)
            return {
                "harness": target.harness,
                "harness_version": desc.harness_version,
                "requested_model": requested_model,
                "resolved_model": resolved_model,
                "requested_effort": target.requested_effort,
                "resolved_effort": resolved_effort,
                "working_dir": target.working_dir,
                "verdict": "unreachable",
                "probe_attempted": False,
                "latency_ms": elapsed_ms,
                "error_kind": "invalid_config",
                "detail": str(exc),
                "missing_capabilities": [],
                "checks": [
                    {
                        "name": "launch_resolution",
                        "status": CheckStatus.FAIL.value,
                        "detail": str(exc),
                    }
                ],
            }

        request = PreflightRequest(
            run_id=PROBE_RUN_ID,
            check_id=check_id,
            harness=target.harness,
            model=resolved_model or requested_model,
            working_dir=target.working_dir,
            effort=target.requested_effort,
            options=target.options,
            probe_timeout_s=timeout_s,
            live=live,
        )
        try:
            report = checker.preflight(request)
        except Exception as exc:
            elapsed_ms = round((self._monotonic() - start) * 1000)
            return {
                "harness": target.harness,
                "harness_version": desc.harness_version,
                "requested_model": requested_model,
                "resolved_model": resolved_model,
                "requested_effort": target.requested_effort,
                "resolved_effort": resolved_effort,
                "working_dir": target.working_dir,
                "verdict": "unreachable",
                "probe_attempted": bool(live),
                "latency_ms": elapsed_ms,
                "error_kind": "probe_failed",
                "detail": f"{type(exc).__name__}: {exc}",
                "missing_capabilities": [],
                "checks": [],
            }

        elapsed_ms = round((self._monotonic() - start) * 1000)
        probe = report.probe
        probe_attempted = bool(probe.attempted) if probe is not None else False
        latency_ms = (
            round(probe.latency_s * 1000)
            if probe is not None and probe.latency_s is not None
            else elapsed_ms
        )

        hard_fail = any(item.status is CheckStatus.FAIL for item in report.items)
        warn_items = [item for item in report.items if item.status is CheckStatus.WARN]

        verdict: str
        error_kind: str | None = None
        detail: str

        if hard_fail:
            verdict = "unreachable"
            error_kind, detail = _first_fail_error_kind(report)
        elif probe is not None and probe.attempted and not probe.responded:
            verdict = "unreachable"
            error_kind = probe.error_kind or "probe_failed"
            detail = probe.detail or "probe did not receive expected response"
        elif warn_items:
            verdict = "degraded"
            detail = "; ".join(f"{item.name}: {item.detail or 'warning'}" for item in warn_items)
        elif probe_attempted and latency_ms >= degraded_latency_ms:
            verdict = "degraded"
            detail = f"slow response ({latency_ms}ms >= {degraded_latency_ms}ms)"
        else:
            verdict = "ready"
            detail = probe.detail if probe is not None and probe.detail else "ok"

        return {
            "harness": target.harness,
            "harness_version": report.harness_version or desc.harness_version,
            "requested_model": requested_model,
            "resolved_model": resolved_model,
            "requested_effort": target.requested_effort,
            "resolved_effort": resolved_effort,
            "working_dir": target.working_dir,
            "verdict": verdict,
            "probe_attempted": probe_attempted,
            "latency_ms": latency_ms,
            "error_kind": error_kind,
            "detail": detail,
            "missing_capabilities": list(report.missing_capabilities),
            "checks": [item.to_dict() for item in report.items],
        }

    def probe(
        self,
        params: Mapping[str, Any],
        actor: Actor | None = None,
    ) -> dict[str, Any]:
        """Probe all distinct agent pairings in parallel without holding `runtime_lock`."""
        wall_start = self._monotonic()
        raw_live = params.get("live", True)
        if not isinstance(raw_live, bool):
            raise ValueError("'live' must be a boolean")
        live = raw_live
        timeout_s = _clamp_timeout(params.get("timeout_s"))
        degraded_latency_ms = _clamp_degraded_ms(params.get("degraded_latency_ms"), timeout_s)

        raw_wd = params.get("working_dir")
        fallback_wd = str(raw_wd).strip() if raw_wd not in (None, "") else self._default_working_dir

        raw_agents = params.get("agents")
        raw_run_id = params.get("run_id")
        if raw_agents is not None:
            if not isinstance(raw_agents, (list, tuple)) or not raw_agents:
                raise ValueError("'agents' must be a non-empty list of agent specs")
            targets = [
                _normalize_agent_entry(entry, idx, fallback_wd)
                for idx, entry in enumerate(raw_agents)
            ]
        elif raw_run_id not in (None, ""):
            targets = self._targets_from_run(str(raw_run_id).strip(), actor, fallback_wd)
        else:
            raise ValueError("agents.probe requires either non-empty 'agents' or 'run_id'")

        # Deduplicate distinct pairings while preserving deterministic order.
        unique_targets: dict[tuple[str, str, str, str, str], _AgentProbeTarget] = {}
        for target in targets:
            key = target.pairing_key()
            if key not in unique_targets:
                unique_targets[key] = target

        results_by_key: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        if len(unique_targets) == 1:
            only_key, only_target = next(iter(unique_targets.items()))
            results_by_key[only_key] = self._probe_single_pairing(
                only_target,
                live=live,
                timeout_s=timeout_s,
                degraded_latency_ms=degraded_latency_ms,
            )
        else:
            max_workers = min(_MAX_PROBE_WORKERS, len(unique_targets))
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=max_workers, thread_name_prefix="swarmhd-probe"
            ) as pool:
                future_map = {
                    pool.submit(
                        self._probe_single_pairing,
                        target,
                        live=live,
                        timeout_s=timeout_s,
                        degraded_latency_ms=degraded_latency_ms,
                    ): key
                    for key, target in unique_targets.items()
                }
                for fut in concurrent.futures.as_completed(future_map):
                    key = future_map[fut]
                    results_by_key[key] = fut.result()

        agent_results: list[dict[str, Any]] = []
        counts = {"ready": 0, "degraded": 0, "unreachable": 0}
        for target in targets:
            base = results_by_key[target.pairing_key()]
            entry = {"agent_id": target.agent_id, **base}
            verdict = str(entry["verdict"])
            if verdict in counts:
                counts[verdict] += 1
            agent_results.append(entry)

        wall_ms = round((self._monotonic() - wall_start) * 1000)
        return {
            "ok": counts["unreachable"] == 0,
            "live": live,
            "timeout_s": timeout_s,
            "wall_ms": wall_ms,
            "summary": {
                "total": len(agent_results),
                "ready": counts["ready"],
                "degraded": counts["degraded"],
                "unreachable": counts["unreachable"],
                "unique_pairings": len(unique_targets),
            },
            "agents": agent_results,
        }


__all__ = [
    "DEFAULT_DEGRADED_LATENCY_MS",
    "DEFAULT_PROBE_TIMEOUT_S",
    "PROBE_RUN_ID",
    "AgentProbeService",
]
