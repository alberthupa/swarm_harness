"""Isolated subprocess worker entrypoint (`python -I -m ...worker_entry`)."""

from __future__ import annotations

import contextlib
import json
import math
import sys
from pathlib import Path
from typing import Any

from swarmh.adapters.evaluator_deterministic.runners import SubprocessCommandExecutor
from swarmh.adapters.evaluator_deterministic.snapshots import ReadOnlyDirView
from swarmh.verifier import VerificationProfile, verify_artifact


def _apply_best_effort_rlimits(timeout_seconds: float) -> None:
    try:
        import resource
    except ImportError:
        return
    cpu_sec = max(2, math.ceil(timeout_seconds) + 2)
    with contextlib.suppress(OSError, ValueError):
        _soft, hard = resource.getrlimit(resource.RLIMIT_CPU)
        new_soft = cpu_sec if hard == resource.RLIM_INFINITY else min(cpu_sec, hard)
        resource.setrlimit(resource.RLIMIT_CPU, (new_soft, hard))
    # Cap files created inside clean room at 64 MiB (best-effort).
    max_fsize = 64 * 1024 * 1024
    with contextlib.suppress(OSError, ValueError):
        _soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
        new_soft = max_fsize if hard == resource.RLIM_INFINITY else min(max_fsize, hard)
        resource.setrlimit(resource.RLIMIT_FSIZE, (new_soft, hard))


def main() -> int:
    raw = sys.stdin.buffer.read()
    payload: dict[str, Any] = json.loads(raw.decode("utf-8"))

    if bool(payload.get("enable_posix_rlimits", True)):
        _apply_best_effort_rlimits(float(payload.get("timeout_seconds", 30.0)))

    profile = VerificationProfile.from_dict(payload["profile"])
    clean_room = Path(str(payload["clean_room_dir"]))
    trusted_raw = payload.get("trusted_scripts_dir")
    trusted_dir = Path(str(trusted_raw)) if trusted_raw is not None else None

    view = ReadOnlyDirView(clean_room)
    executor = SubprocessCommandExecutor(clean_room, trusted_scripts_dir=trusted_dir)
    report = verify_artifact(
        profile,
        view,
        input_digest=str(payload["input_digest"]),
        base_manifest_digest=str(payload.get("base_manifest_digest", "")),
        protected_changes_digest=str(payload.get("protected_changes_digest", "")),
        protected_path_violations=tuple(
            str(p) for p in payload.get("protected_path_violations", ())
        ),
        runner_env_fingerprint=str(payload.get("runner_env_fingerprint", "subprocess")),
        command_executor=executor,
    )
    sys.stdout.buffer.write(report.canonical_bytes())
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
