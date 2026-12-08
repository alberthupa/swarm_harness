"""The one place a client starts a local process (M8, ADR 0017).

Clients are user-facing processes. Three of their jobs need another process: starting swarmd
when the CLI finds none running (arch §14 "the CLI auto-starts ... swarmd"), handing the
terminal to `hc attach` from the cockpit (arch §14 jump-in), and running `swarm bench`, which
composes its own fake runtime in a separate process (M10-T4). All live here so the
architecture guard can allow exactly this module; nothing in a client spawns anything else.
Neither path reaches the core: swarmd is started as its own process and talked to only over
its socket.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path


def swarmd_command(state_dir: str | Path, session: str) -> list[str]:
    return [
        sys.executable,
        "-m",
        "swarm_harness.core.daemon",
        "--state-dir",
        str(Path(state_dir).resolve()),
        "--session",
        session,
    ]


def run_swarmd_foreground(state_dir: str | Path, session: str) -> int:
    return subprocess.call(swarmd_command(state_dir, session))


def spawn_swarmd(state_dir: str | Path, session: str) -> None:
    """Start swarmd detached (own session, no inherited stdio)."""
    subprocess.Popen(
        swarmd_command(state_dir, session),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def bench_command(argv: Sequence[str]) -> list[str]:
    """`swarm bench` runs the bench runner as its own process; it needs no swarmd (M10-T4)."""
    return [sys.executable, "-m", "swarm_harness.core.daemon.bench", *argv]


def run_bench(argv: Sequence[str]) -> int:
    return subprocess.call(bench_command(argv))


def run_attached(argv: Sequence[str]) -> int:
    """Run an interactive command on the current terminal (e.g. `hc attach <session>`)."""
    return subprocess.call(list(argv))


__all__ = [
    "bench_command",
    "run_attached",
    "run_bench",
    "run_swarmd_foreground",
    "spawn_swarmd",
    "swarmd_command",
]
