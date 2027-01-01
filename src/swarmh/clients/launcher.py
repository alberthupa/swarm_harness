"""The one place a client starts a local process (M8, ADR 0017; M11 browser, ADR 0021).

Clients are user-facing processes. Four of their jobs need another process: starting swarmhd
when the CLI finds none running (arch §14 "the CLI auto-starts ... swarmhd"), handing the
terminal to `hc attach` from the cockpit (arch §14 jump-in), and running `swarmh bench`, which
composes its own fake runtime in a separate process (M10-T4), and `swarmh web` opening the
user's browser on the loopback web cockpit (M11-T2). All live here so the
architecture guard can allow exactly this module; nothing in a client spawns anything else.
Neither path reaches the core: swarmhd is started as its own process and talked to only over
its socket.
"""

from __future__ import annotations

import subprocess
import sys
import webbrowser
from collections.abc import Sequence
from pathlib import Path


def swarmd_command(
    state_dir: str | Path,
    session: str,
    *,
    web_port: int | None = None,
    learning_home: str | Path | None = None,
    neon_sync: str | None = None,
    idle_timeout: float | None = None,
) -> list[str]:
    argv = [
        sys.executable,
        "-m",
        "swarmh.core.daemon",
        "--state-dir",
        str(Path(state_dir).resolve()),
        "--session",
        session,
    ]
    if learning_home is not None and str(learning_home).strip():
        argv += ["--learning-home", str(Path(learning_home).expanduser().resolve())]
    if neon_sync is not None and neon_sync.strip():
        argv += ["--neon-sync", neon_sync.strip()]
    if web_port is not None:
        argv += ["--web-port", str(web_port)]
    if idle_timeout is not None and float(idle_timeout) > 0:
        argv += ["--idle-timeout", str(float(idle_timeout))]
    return argv


def run_swarmd_foreground(
    state_dir: str | Path,
    session: str,
    *,
    web_port: int | None = None,
    learning_home: str | Path | None = None,
    neon_sync: str | None = None,
    idle_timeout: float | None = None,
) -> int:
    return subprocess.call(
        swarmd_command(
            state_dir,
            session,
            web_port=web_port,
            learning_home=learning_home,
            neon_sync=neon_sync,
            idle_timeout=idle_timeout,
        )
    )


def spawn_swarmd(
    state_dir: str | Path,
    session: str,
    *,
    web_port: int | None = None,
    learning_home: str | Path | None = None,
    neon_sync: str | None = None,
    idle_timeout: float | None = None,
) -> None:
    """Start swarmhd detached (own session, no inherited stdio)."""
    subprocess.Popen(
        swarmd_command(
            state_dir,
            session,
            web_port=web_port,
            learning_home=learning_home,
            neon_sync=neon_sync,
            idle_timeout=idle_timeout,
        ),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def bench_command(argv: Sequence[str]) -> list[str]:
    """`swarmh bench` runs the bench runner as its own process; it needs no swarmhd (M10-T4)."""
    return [sys.executable, "-m", "swarmh.core.daemon.bench", *argv]


def run_bench(argv: Sequence[str]) -> int:
    return subprocess.call(bench_command(argv))


def rsi_command(argv: Sequence[str]) -> list[str]:
    """`swarmh rsi propose|verify|cycle` runs the Meta-Verifier runner as its own process (M17)."""
    return [sys.executable, "-m", "swarmh.core.daemon.meta_verifier", *argv]


def run_rsi(argv: Sequence[str]) -> int:
    return subprocess.call(rsi_command(argv))


def run_attached(argv: Sequence[str]) -> int:
    """Run an interactive command on the current terminal (e.g. `hc attach <session>`)."""
    return subprocess.call(list(argv))


def open_browser(url: str) -> bool:
    """Open `url` in the user's browser; `False` if no browser could be launched."""
    return webbrowser.open(url, new=2)


__all__ = [
    "bench_command",
    "open_browser",
    "rsi_command",
    "run_attached",
    "run_bench",
    "run_rsi",
    "run_swarmd_foreground",
    "spawn_swarmd",
    "swarmd_command",
]
