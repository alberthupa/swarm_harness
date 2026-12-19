"""Execution runners and trusted script command executor for the deterministic verifier."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from swarmh.adapters.evaluator_deterministic.snapshots import ReadOnlyDirView
from swarmh.verifier import (
    ENGINE_VERSION,
    CanonicalReport,
    CheckRegistry,
    CommandResult,
    Finding,
    VerificationProfile,
    compute_artifact_verification_key,
    default_registry,
    verify_artifact,
)

MAX_CAPTURED_OUTPUT_BYTES = 256 * 1024
_NETWORK_PROXY_KEYS = (
    "http_proxy",
    "https_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "all_proxy",
)


@dataclass(frozen=True, slots=True)
class ExecutionTelemetry:
    """Non-canonical execution metadata excluded from `CanonicalReport`."""

    runner: str
    env_fingerprint: str
    elapsed_ms: int
    cache_hit: bool = False
    timed_out: bool = False
    exit_code: int | None = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "runner": self.runner,
            "env_fingerprint": self.env_fingerprint,
            "elapsed_ms": self.elapsed_ms,
            "cache_hit": self.cache_hit,
            "timed_out": self.timed_out,
            "exit_code": self.exit_code,
        }


@runtime_checkable
class ExecutionRunner(Protocol):
    """Strategy interface isolating how `swarmh.verifier` runs over a clean room."""

    @property
    def name(self) -> str: ...

    def env_fingerprint(self) -> str: ...

    def run(
        self,
        profile: VerificationProfile,
        clean_room_dir: Path,
        *,
        base_manifest_digest: str,
        input_digest: str,
        protected_changes_digest: str,
        protected_path_violations: Sequence[str],
        timeout_seconds: float,
        trusted_scripts_dir: Path | None = None,
    ) -> tuple[CanonicalReport, ExecutionTelemetry]: ...


def _sanitized_env(
    clean_room_dir: Path,
    *,
    extra_env: Mapping[str, str] | None = None,
    allow_network: bool = False,
    env_passthrough: Sequence[str] = (),
) -> dict[str, str]:
    env: dict[str, str] = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(clean_room_dir),
        "LC_ALL": "C.UTF-8",
        "LANG": "C.UTF-8",
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "SWARMH_CLEAN_ROOM": str(clean_room_dir),
        "SWARMH_ALLOW_NETWORK": "1" if allow_network else "0",
    }
    for passthrough in ("VIRTUAL_ENV",):
        if passthrough in os.environ:
            env[passthrough] = os.environ[passthrough]
    if allow_network:
        for key in _NETWORK_PROXY_KEYS:
            if key in os.environ:
                env[key] = os.environ[key]
    for key in env_passthrough:
        if key in os.environ:
            env[key] = os.environ[key]
    if extra_env:
        for k, v in extra_env.items():
            env[str(k)] = str(v)
    return env


def _bounded_decode(raw: bytes | str | None, limit: int = MAX_CAPTURED_OUTPUT_BYTES) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw[:limit].decode("utf-8", errors="replace")
    return raw[:limit]


class SubprocessCommandExecutor:
    """`CommandExecutor` running operator-pinned verification scripts inside a clean room.

    Security invariants:
    - Scripts are resolved inside `trusted_scripts_dir` (if configured) or inside `clean_room_dir`
      (which `compile_profile` already guaranteed is not candidate-editable).
    - Symlinks and path escapes are rejected.
    - When `expected_sha256` is configured, script bytes are verified before execution.
    - Enforces hard wall-clock timeout and bounded stdout/stderr capture.
    """

    def __init__(
        self,
        clean_room_dir: Path,
        *,
        trusted_scripts_dir: Path | None = None,
    ) -> None:
        self._clean_room_dir = clean_room_dir.resolve()
        self._trusted_scripts_dir = (
            trusted_scripts_dir.resolve() if trusted_scripts_dir is not None else None
        )

    def _resolve_script(self, script_path: str) -> Path | None:
        roots: list[Path] = []
        if self._trusted_scripts_dir is not None:
            roots.append(self._trusted_scripts_dir)
        roots.append(self._clean_room_dir)
        for root in roots:
            candidate = (root / script_path).resolve()
            try:
                candidate.relative_to(root)
            except ValueError:
                continue
            if candidate.is_symlink() or not candidate.is_file():
                continue
            return candidate
        return None

    def execute(
        self,
        script_path: str,
        args: tuple[str, ...],
        env: Mapping[str, str],
        timeout_seconds: float,
        *,
        expected_sha256: str | None = None,
        allow_network: bool = False,
        env_passthrough: tuple[str, ...] = (),
    ) -> CommandResult:
        script_file = self._resolve_script(script_path)
        if script_file is None:
            return CommandResult(
                exit_code=127,
                stdout="",
                stderr=f"Trusted script '{script_path}' not found",
                timed_out=False,
            )

        raw_bytes = script_file.read_bytes()
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if expected_sha256 is not None and actual_sha != expected_sha256:
            return CommandResult(
                exit_code=126,
                stdout="",
                stderr=(
                    f"Trusted script '{script_path}' digest mismatch: "
                    f"expected {expected_sha256}, got {actual_sha}"
                ),
                timed_out=False,
                script_digest=actual_sha,
            )

        cmd: list[str]
        if script_file.suffix == ".py":
            cmd = [sys.executable, "-I", str(script_file), *args]
        else:
            cmd = [str(script_file), *args]

        run_env = _sanitized_env(
            self._clean_room_dir,
            extra_env=env,
            allow_network=allow_network,
            env_passthrough=env_passthrough,
        )
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(self._clean_room_dir),
                env=run_env,
                capture_output=True,
                timeout=timeout_seconds,
                check=False,
            )
            return CommandResult(
                exit_code=proc.returncode,
                stdout=_bounded_decode(proc.stdout),
                stderr=_bounded_decode(proc.stderr),
                timed_out=False,
                script_digest=actual_sha,
            )
        except subprocess.TimeoutExpired as exc:
            return CommandResult(
                exit_code=None,
                stdout=_bounded_decode(exc.stdout),
                stderr=_bounded_decode(exc.stderr),
                timed_out=True,
                script_digest=actual_sha,
            )
        except OSError as exc:
            return CommandResult(
                exit_code=126,
                stdout="",
                stderr=str(exc),
                timed_out=False,
                script_digest=actual_sha,
            )


class InProcessRunner:
    """Fast deterministic runner executing `swarmh.verifier` directly in-process."""

    name: str = "inprocess"

    def __init__(self, *, registry: CheckRegistry | None = None) -> None:
        self._registry = registry if registry is not None else default_registry()

    def env_fingerprint(self) -> str:
        return f"inprocess:py{sys.version_info.major}.{sys.version_info.minor}:{ENGINE_VERSION}"

    def run(
        self,
        profile: VerificationProfile,
        clean_room_dir: Path,
        *,
        base_manifest_digest: str,
        input_digest: str,
        protected_changes_digest: str,
        protected_path_violations: Sequence[str],
        timeout_seconds: float,
        trusted_scripts_dir: Path | None = None,
    ) -> tuple[CanonicalReport, ExecutionTelemetry]:
        del timeout_seconds
        start = time.monotonic()
        view = ReadOnlyDirView(clean_room_dir)
        executor = SubprocessCommandExecutor(
            clean_room_dir, trusted_scripts_dir=trusted_scripts_dir
        )
        fp = self.env_fingerprint()
        report = verify_artifact(
            profile,
            view,
            input_digest=input_digest,
            base_manifest_digest=base_manifest_digest,
            protected_changes_digest=protected_changes_digest,
            protected_path_violations=protected_path_violations,
            runner_env_fingerprint=fp,
            registry=self._registry,
            command_executor=executor,
        )
        elapsed_ms = int((time.monotonic() - start) * 1000)
        return report, ExecutionTelemetry(
            runner=self.name,
            env_fingerprint=fp,
            elapsed_ms=elapsed_ms,
            cache_hit=False,
            timed_out=False,
            exit_code=0,
        )


def _error_report(
    *,
    profile: VerificationProfile,
    base_manifest_digest: str,
    input_digest: str,
    protected_changes_digest: str,
    protected_path_violations: Sequence[str],
    env_fp: str,
    code: str,
    message: str,
) -> CanonicalReport:
    vkey = compute_artifact_verification_key(
        profile=profile,
        base_manifest_digest=base_manifest_digest,
        input_digest=input_digest,
        protected_changes_digest=protected_changes_digest,
        runner_env_fingerprint=env_fp,
    )
    return CanonicalReport(
        schema_version=1,
        verification_key=vkey,
        scope="artifact",
        spec_id=profile.id,
        spec_version=profile.version,
        spec_digest=profile.spec_digest,
        input_digest=input_digest,
        verdict="error",
        score_bps=0,
        required_passed=0,
        required_total=sum(1 for c in profile.artifact_checks if c.required),
        findings=(
            Finding(
                check_id="__runner__",
                kind="runner",
                status="error",
                code=code,
                message=message,
            ),
        ),
        protected_path_violations=tuple(sorted(str(p) for p in protected_path_violations)),
        cacheable=False,
    )


class SubprocessRunner:
    """Default production runner isolating `swarmh.verifier` in `python -I` subprocess."""

    name: str = "subprocess"

    def __init__(
        self,
        *,
        python_executable: str | None = None,
        enable_posix_rlimits: bool = True,
        max_output_bytes: int = MAX_CAPTURED_OUTPUT_BYTES,
    ) -> None:
        self._python = python_executable or sys.executable
        self._enable_posix_rlimits = enable_posix_rlimits
        self._max_output_bytes = max_output_bytes

    def env_fingerprint(self) -> str:
        rlimit_tag = (
            "rlimit" if (self._enable_posix_rlimits and os.name == "posix") else "no-rlimit"
        )
        return (
            f"subprocess:{platform.system().lower()}:"
            f"py{sys.version_info.major}.{sys.version_info.minor}:{rlimit_tag}:{ENGINE_VERSION}"
        )

    def run(
        self,
        profile: VerificationProfile,
        clean_room_dir: Path,
        *,
        base_manifest_digest: str,
        input_digest: str,
        protected_changes_digest: str,
        protected_path_violations: Sequence[str],
        timeout_seconds: float,
        trusted_scripts_dir: Path | None = None,
    ) -> tuple[CanonicalReport, ExecutionTelemetry]:
        start = time.monotonic()
        fp = self.env_fingerprint()
        payload = {
            "profile": profile.to_dict(),
            "clean_room_dir": str(clean_room_dir.resolve()),
            "base_manifest_digest": base_manifest_digest,
            "input_digest": input_digest,
            "protected_changes_digest": protected_changes_digest,
            "protected_path_violations": list(protected_path_violations),
            "runner_env_fingerprint": fp,
            "timeout_seconds": timeout_seconds,
            "enable_posix_rlimits": self._enable_posix_rlimits,
            "trusted_scripts_dir": (
                str(trusted_scripts_dir.resolve()) if trusted_scripts_dir is not None else None
            ),
        }
        stdin_bytes = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        # Allow network env & explicit env_passthrough to worker ONLY if declared in script.run.
        any_network = any(
            c.kind == "script.run" and bool(c.params.get("allow_network", False))
            for c in profile.artifact_checks
        )
        passthrough_vars = sorted(
            {
                str(var)
                for c in profile.artifact_checks
                if c.kind == "script.run"
                for var in c.params.get("env_passthrough", ())
            }
        )
        run_env = _sanitized_env(
            clean_room_dir,
            allow_network=any_network,
            env_passthrough=passthrough_vars,
        )

        try:
            proc = subprocess.run(
                [
                    self._python,
                    "-I",
                    "-m",
                    "swarmh.adapters.evaluator_deterministic.worker_entry",
                ],
                cwd=str(clean_room_dir),
                input=stdin_bytes,
                capture_output=True,
                timeout=timeout_seconds,
                check=False,
                env=run_env,
            )
        except subprocess.TimeoutExpired:
            elapsed_ms = int((time.monotonic() - start) * 1000)
            rep = _error_report(
                profile=profile,
                base_manifest_digest=base_manifest_digest,
                input_digest=input_digest,
                protected_changes_digest=protected_changes_digest,
                protected_path_violations=protected_path_violations,
                env_fp=fp,
                code="runner_timeout",
                message=f"Verifier subprocess timed out after {timeout_seconds}s",
            )
            return rep, ExecutionTelemetry(
                runner=self.name,
                env_fingerprint=fp,
                elapsed_ms=elapsed_ms,
                timed_out=True,
                exit_code=None,
            )
        except OSError as exc:
            elapsed_ms = int((time.monotonic() - start) * 1000)
            rep = _error_report(
                profile=profile,
                base_manifest_digest=base_manifest_digest,
                input_digest=input_digest,
                protected_changes_digest=protected_changes_digest,
                protected_path_violations=protected_path_violations,
                env_fp=fp,
                code="runner_os_error",
                message=f"Failed to launch verifier subprocess: {exc}",
            )
            return rep, ExecutionTelemetry(
                runner=self.name,
                env_fingerprint=fp,
                elapsed_ms=elapsed_ms,
                timed_out=False,
                exit_code=None,
            )

        elapsed_ms = int((time.monotonic() - start) * 1000)
        if len(proc.stdout) > self._max_output_bytes:
            rep = _error_report(
                profile=profile,
                base_manifest_digest=base_manifest_digest,
                input_digest=input_digest,
                protected_changes_digest=protected_changes_digest,
                protected_path_violations=protected_path_violations,
                env_fp=fp,
                code="runner_output_too_large",
                message=f"Verifier subprocess output exceeded {self._max_output_bytes} bytes",
            )
            return rep, ExecutionTelemetry(
                runner=self.name,
                env_fingerprint=fp,
                elapsed_ms=elapsed_ms,
                exit_code=proc.returncode,
            )

        if proc.returncode != 0:
            err_tail = _bounded_decode(proc.stderr, 400).strip()
            rep = _error_report(
                profile=profile,
                base_manifest_digest=base_manifest_digest,
                input_digest=input_digest,
                protected_changes_digest=protected_changes_digest,
                protected_path_violations=protected_path_violations,
                env_fp=fp,
                code="runner_nonzero_exit",
                message=f"Verifier subprocess exited with {proc.returncode}: {err_tail}",
            )
            return rep, ExecutionTelemetry(
                runner=self.name,
                env_fingerprint=fp,
                elapsed_ms=elapsed_ms,
                exit_code=proc.returncode,
            )

        try:
            decoded = json.loads(proc.stdout.decode("utf-8"))
            report = CanonicalReport.from_dict(decoded)
        except Exception as exc:
            rep = _error_report(
                profile=profile,
                base_manifest_digest=base_manifest_digest,
                input_digest=input_digest,
                protected_changes_digest=protected_changes_digest,
                protected_path_violations=protected_path_violations,
                env_fp=fp,
                code="runner_malformed_output",
                message=f"Verifier subprocess returned malformed report JSON: {exc}",
            )
            return rep, ExecutionTelemetry(
                runner=self.name,
                env_fingerprint=fp,
                elapsed_ms=elapsed_ms,
                exit_code=proc.returncode,
            )

        return report, ExecutionTelemetry(
            runner=self.name,
            env_fingerprint=fp,
            elapsed_ms=elapsed_ms,
            exit_code=proc.returncode,
        )


__all__ = [
    "MAX_CAPTURED_OUTPUT_BYTES",
    "ExecutionRunner",
    "ExecutionTelemetry",
    "InProcessRunner",
    "SubprocessCommandExecutor",
    "SubprocessRunner",
]
