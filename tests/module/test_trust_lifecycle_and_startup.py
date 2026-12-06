"""Module tests for Codex trust journal lifecycle & daemon startup reconciliation (M4-T6)."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from swarm_harness.adapters.harness_codex import CodexHarnessDriver
from swarm_harness.adapters.session_fake import FakeSessionAdapter
from swarm_harness.adapters.storage_sqlite import SqliteStorageAdapter
from swarm_harness.core.daemon import SwarmExecutionDaemon
from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandStatus,
    Envelope,
    EnvelopeId,
    PrimitiveMode,
    RunId,
)


def _user_cmd(
    run_id: RunId,
    cmd_id: str,
    primitive: str,
    params: dict[str, object],
) -> Envelope:
    return Envelope(
        envelope_id=EnvelopeId(f"env_{cmd_id}"),
        command_id=CommandId(cmd_id),
        run_id=run_id,
        actor=Actor(kind=ActorKind.USER, id="albert"),
        mode=PrimitiveMode.COMMAND,
        primitive=primitive,
        params=params,
    )


@pytest.mark.module
def test_bus_driven_codex_spawn_and_kill_acquires_and_tears_down_trust_lease(
    tmp_path: Path,
) -> None:
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    workspace = tmp_path / "repo_ws"
    workspace.mkdir()
    ws_resolved = str(workspace.resolve())

    # Seed preexisting unrelated user config to verify it is preserved.
    (codex_home / "config.toml").write_text('model = "o3"\n', encoding="utf-8")

    codex_driver = CodexHarnessDriver(
        codex_binary="codex",
        harness_version="0.174.0",
        codex_home=codex_home,
    )
    storage = SqliteStorageAdapter(tmp_path / "store")
    sessions = FakeSessionAdapter()
    run_id = RunId("run_trust_lifecycle_1")

    try:
        daemon = SwarmExecutionDaemon(
            storage=storage,
            session_port=sessions,
            drivers={"codex": codex_driver},
        )
        bus = daemon.bus

        bus.dispatch(_user_cmd(run_id, "c1", "run.create", {"aim": "Trust lifecycle test"}))

        # Spawn Codex agent through CommandBus -> acquires trust lease BEFORE SessionPort.spawn!
        spawn_reply = bus.dispatch(
            _user_cmd(
                run_id,
                "c2",
                "agent.spawn",
                {
                    "agent_id": "ada",
                    "harness": "codex",
                    "model": "default",
                    "options": {"cwd": str(workspace), "permission_profile": "read_only"},
                },
            )
        )
        assert spawn_reply.status is CommandStatus.ACCEPTED
        assert len(sessions.list_sessions(run_id=run_id)) == 1

        # Verify trust lease is recorded in journal and written to config.toml.
        leases_after_spawn = codex_driver.trust_journal.active_leases()
        assert len(leases_after_spawn) == 1
        assert leases_after_spawn[0].run_id == run_id
        assert leases_after_spawn[0].agent_id == "ada"
        assert leases_after_spawn[0].workspace_path == ws_resolved

        parsed_mid = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
        assert parsed_mid["model"] == "o3"
        assert parsed_mid["projects"][ws_resolved]["trust_level"] == "trusted"

        # Stop/kill agent through CommandBus -> stops session AND tears down trust lease!
        kill_reply = bus.dispatch(
            _user_cmd(run_id, "c3", "agent.kill", {"agent_id": "ada", "reason": "done"})
        )
        assert kill_reply.status is CommandStatus.ACCEPTED
        assert list(sessions.list_sessions(run_id=run_id)) == []
        assert codex_driver.trust_journal.active_leases() == ()

        parsed_after = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
        assert parsed_after["model"] == "o3"
        assert ws_resolved not in parsed_after.get("projects", {})
        daemon.close()
    finally:
        storage.close()


@pytest.mark.module
def test_daemon_boot_startup_reconciliation_cleans_stale_trust_leases(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    ws_stale_pid = tmp_path / "ws_stale_pid"
    ws_stale_pid.mkdir()
    ws_inactive_run = tmp_path / "ws_inactive_run"
    ws_inactive_run.mkdir()
    ws_active_run = tmp_path / "ws_active_run"
    ws_active_run.mkdir()

    alive_pids = {4242}
    codex_driver = CodexHarnessDriver(
        codex_binary="codex",
        harness_version="0.174.0",
        codex_home=codex_home,
        is_pid_alive=lambda pid: pid in alive_pids,
    )

    store_dir = tmp_path / "daemon_store"
    storage = SqliteStorageAdapter(store_dir)
    active_run = RunId("run_still_running")
    inactive_run = RunId("run_no_longer_active")

    try:
        # Persist one active run in storage (not terminated) so boot preserves only its lease.
        bootstrap_daemon = SwarmExecutionDaemon(
            storage=storage,
            session_port=FakeSessionAdapter(),
            drivers={"codex": codex_driver},
            reconcile_on_startup=False,
        )
        bootstrap_daemon.bus.dispatch(
            _user_cmd(active_run, "c1", "run.create", {"aim": "Active run"})
        )
        bootstrap_daemon.close()

        # Simulate three trust journal entries before daemon boot:
        # 1. Dead PID lease (crashed daemon)
        dead_lease = codex_driver.trust_journal.acquire(
            run_id=active_run,
            agent_id="dead_agent",
            workspace_path=str(ws_stale_pid),
            owner_pid=99999,
        )
        # 2. Alive PID but run is NOT active in storage
        inactive_lease = codex_driver.trust_journal.acquire(
            run_id=inactive_run,
            agent_id="stale_agent",
            workspace_path=str(ws_inactive_run),
            owner_pid=4242,
        )
        # 3. Alive PID AND run IS active in storage -> must be retained!
        live_lease = codex_driver.trust_journal.acquire(
            run_id=active_run,
            agent_id="live_agent",
            workspace_path=str(ws_active_run),
            owner_pid=4242,
        )
        assert len(codex_driver.trust_journal.active_leases()) == 3

        # Boot a fresh SwarmExecutionDaemon -> startup_reconcile runs automatically!
        booted_daemon = SwarmExecutionDaemon(
            storage=storage,
            session_port=FakeSessionAdapter(),
            drivers={"codex": codex_driver},
            reconcile_on_startup=True,
        )
        report = booted_daemon.last_startup_report
        assert report is not None
        assert report.active_run_ids == (active_run,)
        assert "codex" in report.trust_reports

        codex_report = report.trust_reports["codex"]
        assert dead_lease.lease_id in codex_report.removed_lease_ids
        assert inactive_lease.lease_id in codex_report.removed_lease_ids
        assert live_lease.lease_id not in codex_report.removed_lease_ids
        assert str(ws_stale_pid.resolve()) in codex_report.cleaned_workspaces
        assert str(ws_inactive_run.resolve()) in codex_report.cleaned_workspaces
        assert codex_report.retained_workspaces == (str(ws_active_run.resolve()),)

        # Verify config.toml only retains the active workspace trust entry.
        parsed = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
        assert str(ws_stale_pid.resolve()) not in parsed.get("projects", {})
        assert str(ws_inactive_run.resolve()) not in parsed.get("projects", {})
        assert parsed["projects"][str(ws_active_run.resolve())]["trust_level"] == "trusted"
        booted_daemon.close()
    finally:
        storage.close()
