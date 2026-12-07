"""Local-socket transport adapter for the control API (M8-T1, arch §14, ADR 0017).

A Unix domain socket (mode 0600 in a 0700 directory) on Linux/macOS serving any
`ControlEndpoint` (the core API gateway). Each connection gets a reader thread (decode frames ->
`ControlConnection.handle`) and a writer thread draining an outbound queue, so a slow client
never blocks the command bus that pushes its events. Windows named pipes are a later transport
over the same endpoint.
"""

from __future__ import annotations

import contextlib
import os
import queue
import socket
import threading
from pathlib import Path
from typing import Any

from swarm_harness.core.domain import ControlEndpoint
from swarm_harness.sdk.wire import FrameDecoder, WireError, encode_message

_STOP = object()
_FLUSH_SECONDS = 2.0


class _ClientWorker:
    def __init__(self, gateway: ControlEndpoint, sock: socket.socket) -> None:
        self._sock = sock
        self._outbox: queue.Queue[Any] = queue.Queue()
        self._conn = gateway.connect(self._outbox.put)
        self._writer = threading.Thread(target=self._write_loop, daemon=True, name="swarmd-tx")
        self._reader = threading.Thread(target=self._read_loop, daemon=True, name="swarmd-rx")

    def start(self) -> None:
        self._writer.start()
        self._reader.start()

    def _write_loop(self) -> None:
        while True:
            item = self._outbox.get()
            if item is _STOP:
                return
            try:
                self._sock.sendall(encode_message(item))
            except OSError:
                self._conn.close()
                return

    def _read_loop(self) -> None:
        decoder = FrameDecoder()
        try:
            while True:
                chunk = self._sock.recv(65536)
                if not chunk:
                    break
                for message in decoder.feed(chunk):
                    self._conn.handle(message)
        except (OSError, WireError):
            pass
        finally:
            self.stop()

    def stop(self) -> None:
        """Close gracefully: frames already queued (e.g. a shutdown reply) are sent first."""
        self._conn.close()
        self._outbox.put(_STOP)
        if self._writer.is_alive() and threading.current_thread() is not self._writer:
            self._writer.join(timeout=_FLUSH_SECONDS)
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            self._sock.close()


class UnixSocketServer:
    """Serve one `ControlEndpoint` on a Unix domain socket until `close()`."""

    def __init__(self, gateway: ControlEndpoint, path: str | Path) -> None:
        self._gateway = gateway
        self._path = Path(path)
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._workers: list[_ClientWorker] = []
        self._lock = threading.Lock()
        self._closing = False

    @property
    def path(self) -> Path:
        return self._path

    def start(self) -> UnixSocketServer:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(self._path.parent, 0o700)
        if self._path.exists():
            self._path.unlink()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old_umask = os.umask(0o177)
        try:
            sock.bind(str(self._path))
        finally:
            os.umask(old_umask)
        sock.listen(16)
        self._sock = sock
        self._thread = threading.Thread(target=self._accept_loop, daemon=True, name="swarmd")
        self._thread.start()
        return self

    def _accept_loop(self) -> None:
        assert self._sock is not None
        while True:
            try:
                client, _ = self._sock.accept()
            except OSError:
                return
            worker = _ClientWorker(self._gateway, client)
            with self._lock:
                if self._closing:
                    worker.stop()
                    return
                self._workers.append(worker)
            worker.start()

    def serve_forever(self) -> None:
        if self._thread is None:
            self.start()
        assert self._thread is not None
        self._thread.join()

    def close(self) -> None:
        with self._lock:
            self._closing = True
            workers = list(self._workers)
            self._workers.clear()
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                self._sock.close()
        for worker in workers:
            worker.stop()
        if self._thread is not None:
            self._thread.join(timeout=5)
        with contextlib.suppress(OSError):
            self._path.unlink()

    def __enter__(self) -> UnixSocketServer:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.close()


__all__ = ["UnixSocketServer"]
