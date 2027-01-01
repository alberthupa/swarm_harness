"""Tests for zero-idle-CPU telemetry sync, event-driven scheduler loop, idle shutdown,
cross-directory daemon registry (`daemon list` / `stop --all`), and stray-autostart guards.
"""

from __future__ import annotations

import io
import json
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from swarmh.adapters.storage_memory import InMemoryStorageAdapter
from swarmh.adapters.storage_sqlite import SqliteLedgerAdapter, SqliteStorageAdapter
from swarmh.adapters.user_config import JsonUserConfigAdapter
from swarmh.clients.cli.main import EXIT_ERROR, EXIT_OK, main
from swarmh.core.daemon.serve import LocalSwarmd
from swarmh.core.daemon.telemetry import TelemetrySyncService
from swarmh.core.domain import (
    Actor,
    ActorKind,
    Event,
    NeonConfig,
    RunId,
    RunTelemetrySummary,
    UserConfig,
)
from swarmh.core.kernel import CommandBus, KernelScheduler, load_primitive_registry
from swarmh.sdk.paths import resolve_daemons_dir


class _FakeSink:
    sink_id = "neon"

    def __init__(self) -> None:
        self.events: list[tuple[str, int]] = []
        self.schema_calls = 0

    def ensure_schema(self) -> None:
        self.schema_calls += 1

    def upsert_instance(self, instance_id: str, host_label: str, updated_at_ms: int) -> None:
        del instance_id, host_label, updated_at_ms

    def push_events(self, run_id: str, events: Sequence[Event]) -> int:
        for ev in events:
            self.events.append((run_id, ev.seq))
        return len(events)

    def push_run_summary(self, summary: RunTelemetrySummary) -> None:
        del summary

    def push_genome(self, **kwargs: Any) -> None:
        del kwargs

    def push_verdict(self, **kwargs: Any) -> None:
        del kwargs

    def close(self) -> None:
        pass


class _SpyStorage(SqliteStorageAdapter):
    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.load_events_calls: list[tuple[str, int]] = []

    def load_events(
        self,
        run_id: RunId,
        *,
        after_seq: int = 0,
        up_to_seq: int | None = None,
    ) -> tuple[Event, ...]:
        self.load_events_calls.append((str(run_id), after_seq))
        return super().load_events(run_id, after_seq=after_seq, up_to_seq=up_to_seq)


def _make_bus(storage: Any) -> CommandBus:
    return CommandBus(registry=load_primitive_registry(), storage=storage)


def test_telemetry_sync_uses_after_seq_and_skips_idle_rescan(tmp_path: Path) -> None:
    storage = _SpyStorage(tmp_path / "store")
    ledger = SqliteLedgerAdapter(tmp_path / "ledger.db")
    svc: TelemetrySyncService | None = None
    try:
        cfg_adapter = JsonUserConfigAdapter(tmp_path / "config.json")
        cfg_adapter.save(
            UserConfig(neon=NeonConfig(enabled=True, flush_interval_seconds=0.05, batch_size=100))
        )
        sink = _FakeSink()

        bus = _make_bus(storage)
        run_id = RunId("run_idle_spy")
        svc_actor = Actor(kind=ActorKind.SERVICE, id="test_svc")

        # Emit 2 real events via record_plugin_event.
        bus.record_plugin_event(
            run_id,
            event_type="diagnostic.raised",
            payload={"diagnostic": "k1", "kind": "k1", "severity": "info"},
            actor=svc_actor,
        )
        bus.record_plugin_event(
            run_id,
            event_type="diagnostic.raised",
            payload={"diagnostic": "k2", "kind": "k2", "severity": "info"},
            actor=svc_actor,
        )

        storage.load_events_calls.clear()
        svc = TelemetrySyncService(
            bus=bus,
            ledger=ledger,
            user_config=cfg_adapter,
            state_dir=str(tmp_path / ".swarmh"),
            storage=storage,
            env_sync_override=True,
            database_url_provider=lambda: "postgresql://u:p@localhost/db",
            sink_factory=lambda _url, _cfg: sink,
        )
        svc.flush()
        assert sink.events == [(str(run_id), 1), (str(run_id), 2)]
        assert storage.load_events_calls == [(str(run_id), 0)]

        # Idle drains MUST NOT call load_events() when last_seq <= cursor.last_seq.
        storage.load_events_calls.clear()
        svc._drain_once(force=False)
        svc._drain_once(force=False)
        assert storage.load_events_calls == []

        # Let the worker's single initial boot drain settle, then sleep > 6x flush_interval_seconds:
        # worker must NOT spin re-draining while idle.
        time.sleep(0.08)
        schema_before = sink.schema_calls
        storage.load_events_calls.clear()
        time.sleep(0.35)
        assert sink.schema_calls == schema_before
        assert storage.load_events_calls == []

        # New bus event wakes worker immediately and queries strictly with after_seq=2.
        bus.record_plugin_event(
            run_id,
            event_type="diagnostic.raised",
            payload={"diagnostic": "k3", "kind": "k3", "severity": "info"},
            actor=svc_actor,
        )
        deadline = time.monotonic() + 2.0
        while len(sink.events) < 3 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert sink.events[-1] == (str(run_id), 3)
        assert storage.load_events_calls == [(str(run_id), 2)]
    finally:
        if svc is not None:
            svc.close()
        storage.close()
        ledger.close()


def test_scheduler_wait_wakes_immediately_on_wake_and_schedule() -> None:
    storage = InMemoryStorageAdapter()
    bus = _make_bus(storage)
    scheduler = KernelScheduler(bus)

    # Wakes immediately on explicit wake() even when no timers exist.
    done = threading.Event()
    t0 = time.monotonic()

    def _waiter() -> None:
        scheduler.wait_until_due_or_wakeup(max_wait_seconds=10.0)
        done.set()

    th = threading.Thread(target=_waiter, daemon=True)
    th.start()
    time.sleep(0.05)
    assert not done.is_set()
    scheduler.wake()
    assert done.wait(timeout=1.0)
    assert time.monotonic() - t0 < 1.0


def test_local_swarmd_idle_timeout_exits_cleanly_and_registers_daemon(tmp_path: Path) -> None:
    state = tmp_path / "proj" / ".swarmh"
    lhome = tmp_path / "learning"
    daemon = LocalSwarmd(
        state,
        learning_home=lhome,
        config_path=tmp_path / "config.json",
        session="fake",
        neon_sync=False,
        idle_timeout=0.2,
    )
    daemon.start()
    reg_dir = resolve_daemons_dir(lhome)
    reg_files = list(reg_dir.glob("*.json"))
    assert len(reg_files) == 1
    reg_data = json.loads(reg_files[0].read_text(encoding="utf-8"))
    assert reg_data["state_dir"] == str(state.resolve())
    assert reg_data["idle_timeout"] == 0.2

    t0 = time.monotonic()
    try:
        daemon.run_until_stopped()
    finally:
        daemon.close()
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0
    # Clean close unregisters the daemon entry.
    assert list(reg_dir.glob("*.json")) == []


def test_read_only_cli_and_env_no_autostart_never_create_stray_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing_dir = tmp_path / "never_created" / ".swarmh"
    for cmd in (["runs"], ["telemetry", "status"], ["ledger", "status"]):
        out = io.StringIO()
        code = main(["--state-dir", str(missing_dir), "--session", "fake", *cmd], out=out)
        assert code == EXIT_ERROR
        assert not missing_dir.exists()

    # SWARMH_NO_AUTOSTART=1 blocks even mutating commands like `new`.
    monkeypatch.setenv("SWARMH_NO_AUTOSTART", "1")
    out = io.StringIO()
    code = main(["--state-dir", str(missing_dir), "--session", "fake", "new", "test aim"], out=out)
    assert code == EXIT_ERROR
    assert not missing_dir.exists()


def test_daemon_list_prunes_stale_and_stop_all_stops_multiple_daemons(tmp_path: Path) -> None:
    lhome = tmp_path / "learning"
    reg_dir = resolve_daemons_dir(lhome)
    reg_dir.mkdir(parents=True, exist_ok=True)
    # Seed a stale dead-PID entry to verify automatic pruning.
    stale = reg_dir / "deaddeaddeaddead.json"
    stale.write_text(
        json.dumps({"pid": 99999999, "state_dir": str(tmp_path / "gone"), "socket": "/tmp/nope"}),
        encoding="utf-8",
    )

    state_a = tmp_path / "a" / ".swarmh"
    state_b = tmp_path / "b" / ".swarmh"
    out = io.StringIO()
    assert (
        main(
            [
                "--state-dir",
                str(state_a),
                "--learning-home",
                str(lhome),
                "--session",
                "fake",
                "daemon",
                "start",
            ],
            out=out,
        )
        == EXIT_OK
    )
    assert (
        main(
            [
                "--state-dir",
                str(state_b),
                "--learning-home",
                str(lhome),
                "--session",
                "fake",
                "daemon",
                "start",
            ],
            out=out,
        )
        == EXIT_OK
    )

    try:
        list_out = io.StringIO()
        assert (
            main(["--learning-home", str(lhome), "--json", "daemon", "list"], out=list_out)
            == EXIT_OK
        )
        listed = json.loads(list_out.getvalue())
        dirs = {entry["state_dir"] for entry in listed}
        assert dirs == {str(state_a.resolve()), str(state_b.resolve())}
        assert not stale.exists()

        stop_out = io.StringIO()
        assert (
            main(
                ["--learning-home", str(lhome), "--json", "daemon", "stop", "--all"],
                out=stop_out,
            )
            == EXIT_OK
        )
        stopped = json.loads(stop_out.getvalue())["stopped"]
        assert {entry["state_dir"] for entry in stopped} == {
            str(state_a.resolve()),
            str(state_b.resolve()),
        }

        after_out = io.StringIO()
        assert (
            main(["--learning-home", str(lhome), "--json", "daemon", "list"], out=after_out)
            == EXIT_OK
        )
        assert json.loads(after_out.getvalue()) == []
    finally:
        # Ensure no leaked processes even if an assertion failed mid-test.
        for s in (state_a, state_b):
            main(["--state-dir", str(s), "daemon", "stop"], out=io.StringIO())


def test_proposer_and_bench_set_no_autostart_in_spawn_env() -> None:
    import inspect

    from swarmh.core.daemon import bench, proposer

    assert "SWARMH_NO_AUTOSTART" in inspect.getsource(proposer)
    assert "SWARMH_NO_AUTOSTART" in inspect.getsource(bench)
