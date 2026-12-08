"""`swarmd` process: the composition root behind the local control socket (M8-T1, arch §14).

`python -m swarm_harness.core.daemon --state-dir DIR` builds a `SwarmDaemon` over SQLite
storage, exposes it through `ControlGateway` on `DIR/swarmd.sock`, and drives kernel timers.
Clients authenticate with a token from `DIR/tokens/` (mode 0600): `user.token` binds the
`user` actor, `operator.token` the `operator` actor (arch §8.1: the actor is derived from an
authenticated token, never from a client-supplied field).
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import FrameType

from swarm_harness.adapters.control_socket import (
    UnixSocketServer,
    binary_on_path,
    read_or_create_token,
)
from swarm_harness.adapters.session_fake import FakeSessionAdapter
from swarm_harness.adapters.session_hc import HcSessionAdapter
from swarm_harness.adapters.storage_sqlite import SqliteLedgerAdapter, SqliteStorageAdapter
from swarm_harness.core.api import ControlGateway, ExtensionMethod, default_principals
from swarm_harness.core.daemon.runtime import SwarmDaemon
from swarm_harness.core.domain import Actor, SessionPort

SOCKET_NAME = "swarmd.sock"
LEDGER_NAME = "ledger.db"
#: Ledger methods that write files or rewrite derived tables are user-only.
_USER_ONLY_LEDGER_METHODS = frozenset({"ledger.export", "ledger.rebuild", "ledger.distill"})
USER_TOKEN = "user.token"
OPERATOR_TOKEN = "operator.token"
_TICK_SECONDS = 0.25


@dataclass(frozen=True, slots=True)
class DaemonPaths:
    state_dir: Path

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
    def ledger(self) -> Path:
        return self.state_dir / LEDGER_NAME


def ensure_tokens(paths: DaemonPaths) -> tuple[str, str]:
    """Return (user_token, operator_token), creating 0600 token files on first start."""
    return (
        read_or_create_token(paths.tokens / USER_TOKEN),
        read_or_create_token(paths.tokens / OPERATOR_TOKEN),
    )


def _session_port(kind: str, hc_binary: str) -> SessionPort:
    if kind == "fake":
        return FakeSessionAdapter()
    if kind == "hc":
        if not binary_on_path(hc_binary):
            msg = f"'{hc_binary}' not found on PATH; install hc or start with --session fake"
            raise SystemExit(msg)
        return HcSessionAdapter(hc_binary=hc_binary)
    msg = f"unknown session adapter '{kind}'"
    raise SystemExit(msg)


class LocalSwarmd:
    """One swarmd: storage + daemon + gateway + socket server + timer loop."""

    def __init__(
        self,
        state_dir: Path | str,
        *,
        session: str = "fake",
        hc_binary: str = "hc",
        session_port: SessionPort | None = None,
        extra_principals: Mapping[str, Actor] | None = None,
    ) -> None:
        self.paths = DaemonPaths(Path(state_dir).resolve())
        user_token, operator_token = ensure_tokens(self.paths)
        self.storage = SqliteStorageAdapter(self.paths.store)
        self.ledger = SqliteLedgerAdapter(self.paths.ledger)
        self.daemon = SwarmDaemon(
            storage=self.storage,
            session_port=session_port
            if session_port is not None
            else _session_port(session, hc_binary),
            ledger=self.ledger,
        )
        learning = self.daemon.learning
        extensions = (
            {
                name: ExtensionMethod(handler, user_only=name in _USER_ONLY_LEDGER_METHODS)
                for name, handler in learning.wire_methods().items()
            }
            if learning is not None
            else {}
        )
        self.gateway = ControlGateway(
            self.daemon.bus,
            principals={
                **default_principals(user_token, operator_token),
                **dict(extra_principals or {}),
            },
            on_shutdown=self.stop,
            extensions=extensions,
        )
        self._stop = threading.Event()
        self.server = UnixSocketServer(self.gateway, self.paths.socket)

    def start(self) -> LocalSwarmd:
        self.server.start()
        return self

    def run_until_stopped(self) -> None:
        """Fire due kernel timers (approval timeouts, health watches, interaction clocks)."""
        scheduler = self.daemon.scheduler
        while not self._stop.is_set():
            wait = scheduler.seconds_until_next_timer()
            self._stop.wait(_TICK_SECONDS if wait is None else min(wait, _TICK_SECONDS))
            with self.gateway.runtime_lock:
                scheduler.tick()

    def stop(self) -> None:
        self._stop.set()

    def close(self) -> None:
        self._stop.set()
        self.server.close()
        self.gateway.close()
        self.daemon.close()
        self.storage.close()
        self.ledger.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="swarmd", description="Swarm Harness daemon")
    parser.add_argument("--state-dir", default=os.environ.get("SWARM_STATE_DIR", ".swarm"))
    parser.add_argument("--session", choices=("hc", "fake"), default="hc")
    parser.add_argument("--hc-binary", default="hc")
    args = parser.parse_args(argv)

    swarmd = LocalSwarmd(args.state_dir, session=args.session, hc_binary=args.hc_binary)

    def _graceful(_sig: int, _frame: FrameType | None) -> None:
        swarmd.stop()

    signal.signal(signal.SIGTERM, _graceful)
    signal.signal(signal.SIGINT, _graceful)
    swarmd.start()
    print(f"swarmd listening on {swarmd.paths.socket}", file=sys.stderr, flush=True)
    try:
        swarmd.run_until_stopped()
    finally:
        swarmd.close()
    return 0


__all__ = ["DaemonPaths", "LocalSwarmd", "ensure_tokens", "main"]
