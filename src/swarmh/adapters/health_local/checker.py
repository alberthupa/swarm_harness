"""Local preflight checker: real static checks + bounded probe via SessionPort (M6-T2).

Static checks (arch §10.2.1): harness binary on PATH, model resolvable/accepted by the driver,
working directory exists and is writable, required credential env vars present, capability
descriptor loaded. Gaps in mid-run messaging / telemetry are reported as missing capabilities
(degraded, not unhealthy). The probe launches a throwaway session through the SessionPort, sends a
fixed prompt with a nonce, waits with `send(wait_until_idle=True, timeout_s=...)`, verifies the
transformed nonce in the output, and always stops the session.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from swarmh.core.domain import (
    CheckStatus,
    HarnessDriverPort,
    HarnessLaunchRequest,
    HealthCheckItem,
    PreflightReport,
    PreflightRequest,
    ProbeOutcome,
    SessionPort,
    SessionState,
)

PREFLIGHT_LABEL = "swarm.preflight"


def directory_fingerprint(working_dir: str | None) -> str:
    """Identity of a directory for cache invalidation: real path, inode, writability."""
    if not working_dir:
        return "nodir"
    path = Path(working_dir)
    try:
        st = path.stat()
    except OSError:
        return f"missing:{working_dir}"
    writable = os.access(path, os.W_OK)
    return f"{path.resolve()}|{st.st_dev}:{st.st_ino}|w={int(writable)}"


class LocalHealthChecker:
    """HealthCheckerPort for a real harness, backed by its HarnessDriverPort and a SessionPort."""

    def __init__(
        self,
        driver: HarnessDriverPort,
        session_port: SessionPort | None = None,
        *,
        required_env: Sequence[str] = (),
        env: Mapping[str, str] | None = None,
        which: Callable[[str], str | None] = shutil.which,
        probe: bool = True,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._driver = driver
        self._session_port = session_port
        self._required_env = tuple(required_env)
        self._env = env if env is not None else os.environ
        self._which = which
        self._probe_enabled = probe and session_port is not None
        self._monotonic = monotonic

    @property
    def harness_id(self) -> str:
        return self._driver.harness_id

    def cache_identity(self, request: PreflightRequest) -> str:
        version = self._driver.capability_descriptor().harness_version
        return f"{version}|{directory_fingerprint(request.working_dir)}"

    def _static_checks(
        self, request: PreflightRequest
    ) -> tuple[list[HealthCheckItem], tuple[str, ...], HarnessLaunchRequest | None]:
        items: list[HealthCheckItem] = []
        descriptor = self._driver.capability_descriptor()
        items.append(
            HealthCheckItem(
                "capability_descriptor",
                CheckStatus.PASS,
                f"{descriptor.harness} {descriptor.harness_version}",
            )
        )

        launch = HarnessLaunchRequest(
            run_id=request.run_id,
            agent_id=f"preflight-{request.check_id}",
            model=request.model,
            effort=request.effort,
            cwd=request.working_dir,
            labels={PREFLIGHT_LABEL: request.check_id},
            name=f"preflight-{request.check_id}",
        )
        try:
            plan = self._driver.resolve_launch(launch)
        except Exception as exc:
            items.append(HealthCheckItem("launch_resolution", CheckStatus.FAIL, str(exc)))
            return items, (), None

        binary = plan.spawn_spec.argv[0] if plan.spawn_spec.argv else ""
        found = self._which(binary) if binary else None
        items.append(
            HealthCheckItem(
                "binary",
                CheckStatus.PASS if found else CheckStatus.FAIL,
                found or f"'{binary}' not found on PATH",
            )
        )

        resolved_model = plan.resolved_settings.resolved_model
        if descriptor.models and resolved_model not in descriptor.models:
            items.append(
                HealthCheckItem(
                    "model",
                    CheckStatus.WARN,
                    f"'{resolved_model}' not in advertised models {list(descriptor.models)}",
                )
            )
        else:
            items.append(HealthCheckItem("model", CheckStatus.PASS, resolved_model))

        if request.working_dir:
            wd = Path(request.working_dir)
            if not wd.is_dir():
                items.append(HealthCheckItem("working_dir", CheckStatus.FAIL, "does not exist"))
            elif not os.access(wd, os.W_OK):
                items.append(HealthCheckItem("working_dir", CheckStatus.FAIL, "not writable"))
            else:
                items.append(HealthCheckItem("working_dir", CheckStatus.PASS, str(wd)))

        missing_env = [k for k in self._required_env if not self._env.get(k)]
        if self._required_env:
            items.append(
                HealthCheckItem(
                    "credentials",
                    CheckStatus.FAIL if missing_env else CheckStatus.PASS,
                    f"missing env: {missing_env}" if missing_env else "present",
                )
            )

        sup = descriptor.supports
        missing: list[str] = []
        if not sup.deliver_message_midrun:
            missing.append("deliver_message_midrun")
        if not sup.cost_reporting:
            missing.append("cost_reporting")
        if str(sup.token_usage) in {"none", ""}:
            missing.append("token_usage")
        return items, tuple(missing), launch

    def _run_probe(self, request: PreflightRequest, launch: HarnessLaunchRequest) -> ProbeOutcome:
        port = self._session_port
        if port is None:
            return ProbeOutcome(attempted=False, detail="no session port")
        descriptor = self._driver.capability_descriptor()
        timeout = (
            request.probe_timeout_s
            if request.probe_timeout_s is not None
            else float(descriptor.health.probe_timeout_s)
        )
        nonce = hashlib.sha256(request.check_id.encode("utf-8")).hexdigest()[:8]
        expected = f"PREFLIGHT-{nonce.upper()}"
        prompt = (
            "Health check. Do not use tools. Reply with exactly one line: the text "
            f"'preflight-{nonce}' converted to UPPERCASE."
        )
        session_id: str | None = None
        lease = None
        start = self._monotonic()
        try:
            plan = self._driver.resolve_launch(launch)
            if launch.cwd:
                lease = self._driver.setup_trust(
                    run_id=launch.run_id,
                    agent_id=launch.agent_id,
                    workspace_path=launch.cwd,
                )
            session_id = port.spawn(plan.spawn_spec)
            turn_before = port.status(session_id).turn
            receipt = port.send(session_id, prompt, wait_until_idle=True, timeout_s=timeout)
            if not receipt.delivered:
                latency = round(self._monotonic() - start, 3)
                return ProbeOutcome(
                    attempted=True, responded=False, latency_s=latency, detail="not delivered"
                )
            wall_deadline = time.monotonic() + timeout
            deadline = start + timeout
            output = port.read(session_id, tail_lines=200)
            responded = expected in output
            saw_working = False
            while (
                not responded and self._monotonic() < deadline and time.monotonic() < wall_deadline
            ):
                st = port.status(session_id)
                if st.state is SessionState.WORKING:
                    saw_working = True
                elif (
                    st.state.is_terminal()
                    or st.state is SessionState.ERROR
                    or (
                        (saw_working or st.turn > turn_before) and st.state.is_ready_for_turn_send()
                    )
                ):
                    output = port.read(session_id, tail_lines=200)
                    responded = expected in output
                    break
                remaining = min(deadline - self._monotonic(), wall_deadline - time.monotonic())
                if remaining <= 0:
                    break
                time.sleep(min(0.2, max(0.01, remaining)))
                output = port.read(session_id, tail_lines=200)
                responded = expected in output
            latency = round(self._monotonic() - start, 3)
            return ProbeOutcome(
                attempted=True,
                responded=responded,
                latency_s=latency,
                detail="ok" if responded else f"expected '{expected}' not in output",
            )
        except Exception as exc:
            return ProbeOutcome(
                attempted=True,
                responded=False,
                latency_s=round(self._monotonic() - start, 3),
                detail=f"{type(exc).__name__}: {exc}",
            )
        finally:
            if session_id is not None:
                with contextlib.suppress(Exception):  # best-effort probe teardown
                    port.stop(session_id, remove=True)
            if lease is not None:
                with contextlib.suppress(Exception):  # best-effort trust teardown
                    self._driver.teardown_trust(lease)

    def preflight(self, request: PreflightRequest) -> PreflightReport:
        items, missing, launch = self._static_checks(request)
        version = self._driver.capability_descriptor().harness_version
        hard_fail = any(i.status is CheckStatus.FAIL for i in items)
        probe: ProbeOutcome | None = None
        if launch is not None and not hard_fail:
            if self._probe_enabled and self._driver.capability_descriptor().health.preflight_probe:
                probe = self._run_probe(request, launch)
            else:
                probe = ProbeOutcome(attempted=False, detail="probe disabled")
        return PreflightReport(
            items=tuple(items),
            probe=probe,
            missing_capabilities=missing,
            harness_version=version,
        )


__all__ = ["PREFLIGHT_LABEL", "LocalHealthChecker", "directory_fingerprint"]
