"""Registry-driven CLI against a real swarmhd (M8-T2)."""

from __future__ import annotations

import io
import json
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from swarmh.clients.cli.main import (
    EXIT_ERROR,
    EXIT_OK,
    EXIT_PENDING,
    EXIT_REJECTED,
    build_parser,
    coerce_value,
    envelope_from_args,
    main,
)
from swarmh.core.daemon.serve import LocalSwarmd
from swarmh.core.domain import Actor, ActorKind
from swarmh.sdk.surface import load_surface

RUN = "run_cli_01"


@pytest.fixture
def swarmhd(tmp_path: Path) -> Iterator[LocalSwarmd]:
    server = LocalSwarmd(tmp_path / "state", session="fake").start()
    yield server
    server.close()


def _swarm(swarmhd: LocalSwarmd, *argv: str) -> tuple[int, str]:
    out = io.StringIO()
    code = main(["--state-dir", str(swarmhd.paths.state_dir), "--no-autostart", *argv], out=out)
    return code, out.getvalue()


@pytest.mark.integration
def test_primitive_subcommands_submit_through_the_bus(swarmhd: LocalSwarmd) -> None:
    code, text = _swarm(swarmhd, "run.create", "--run", RUN, "--aim", "cli aim")
    assert code == EXIT_OK, text
    assert text.startswith("accepted cmd_")
    assert "run.created#1" in text

    code, text = _swarm(
        swarmhd, "hypothesis.add", "--run", RUN, "--hypothesis-id", "h1", "--statement", "s"
    )
    assert code == EXIT_OK, text

    code, text = _swarm(swarmhd, "--json", "events", RUN)
    events = [json.loads(line) for line in text.splitlines()]
    assert events[0]["type"] == "run.created"
    assert events[0]["actor"] == {"kind": "user", "id": "user"}


@pytest.mark.integration
def test_supervised_flow_pending_then_approved_from_the_cli(tmp_path: Path) -> None:
    agent_token = "agent-secret"
    swarmhd = LocalSwarmd(
        tmp_path / "state",
        session="fake",
        extra_principals={agent_token: Actor(kind=ActorKind.SWARM_AGENT, id="bo")},
    ).start()
    try:
        (swarmhd.paths.tokens / "agent.token").write_text(agent_token, encoding="utf-8")
        code, text = _swarm(swarmhd, "new", "approve via cli", "--run-id", RUN)
        assert code == EXIT_OK
        assert text.splitlines()[0] == RUN

        code, text = _swarm(
            swarmhd,
            "--token",
            "agent.token",
            "topology.reconfigure",
            "--run",
            RUN,
            "--graph",
            "mesh",
        )
        assert code == EXIT_PENDING, text
        command_id = text.split()[2].rstrip(":")
        assert f"swarmh approval.grant --run {RUN} --command-id {command_id}" in text

        code, text = _swarm(swarmhd, "approvals", RUN)
        assert code == EXIT_OK
        assert command_id in text and "swarm_agent:bo" in text

        code, text = _swarm(swarmhd, "approval.grant", "--run", RUN, "--command-id", command_id)
        assert code == EXIT_OK, text
        code, text = _swarm(swarmhd, "--json", "events", RUN)
        types = [json.loads(line)["type"] for line in text.splitlines()]
        assert types[-3:] == ["approval.granted", "topology.reconfigured", "approval.executed"]
        code, text = _swarm(swarmhd, "approvals", RUN)
        assert "(no pending approvals)" in text
    finally:
        swarmhd.close()


@pytest.mark.integration
def test_rejected_commands_exit_nonzero_with_the_reason(swarmhd: LocalSwarmd) -> None:
    _swarm(swarmhd, "new", "reject", "--run-id", RUN)
    code, text = _swarm(swarmhd, "approval.grant", "--run", RUN, "--command-id", "cmd_missing")
    assert code == EXIT_REJECTED
    assert "approval_not_pending" in text


@pytest.mark.integration
def test_bad_values_are_usage_errors_before_anything_is_sent(
    swarmhd: LocalSwarmd, capsys: pytest.CaptureFixture[str]
) -> None:
    _swarm(swarmhd, "new", "values", "--run-id", RUN)
    code, _ = _swarm(swarmhd, "budget.set", "--run", RUN, "--max-tokens", "lots")
    assert code == EXIT_ERROR
    assert "max_tokens: expected integer" in capsys.readouterr().err
    code, text = _swarm(swarmhd, "--json", "events", RUN)
    types = [json.loads(line)["type"] for line in text.splitlines()]
    assert types == ["run.created", "rsi.advice.recorded"]  # bad budget.set logged nothing


@pytest.mark.integration
def test_runs_snapshot_and_status(swarmhd: LocalSwarmd) -> None:
    _swarm(swarmhd, "new", "listing", "--run-id", RUN)
    code, text = _swarm(swarmhd, "runs")
    assert code == EXIT_OK and RUN in text and "listing" in text
    code, text = _swarm(swarmhd, "snapshot", RUN)
    assert json.loads(text)["projections"]["run_state"]["aim"] == "listing"
    code, text = _swarm(swarmhd, "daemon", "status")
    assert code == EXIT_OK and "running" in text


@pytest.mark.integration
def test_daemon_stop_is_user_only_and_reports_success_from_a_running_daemon(
    tmp_path: Path,
) -> None:
    """The real serve loop: stop is acknowledged before the socket closes (M8-check B1)."""
    server = LocalSwarmd(tmp_path / "state", session="fake").start()

    def serve() -> None:  # what `swarmhd` main() does, minus signal handlers
        try:
            server.run_until_stopped()
        finally:
            server.close()

    loop = threading.Thread(target=serve, daemon=True)
    loop.start()
    try:
        code, _ = _swarm(server, "--token", "operator.token", "daemon", "stop")
        assert code == EXIT_ERROR
        assert loop.is_alive()
        code, text = _swarm(server, "daemon", "stop")
        assert (code, text) == (EXIT_OK, "swarmhd stopped\n")
        loop.join(timeout=5)
        assert not loop.is_alive()
        code, text = _swarm(server, "daemon", "status")
        assert code == EXIT_REJECTED and "not running" in text
    finally:
        server.close()


@pytest.mark.integration
def test_daemon_start_and_stop_as_real_processes(tmp_path: Path) -> None:
    """Detached swarmhd + `daemon stop` end to end, repeated to catch the reply/close race."""
    state = str(tmp_path / "state")
    for _ in range(3):
        out = io.StringIO()
        assert main(["--state-dir", state, "--session", "fake", "daemon", "start"], out=out) == 0
        out = io.StringIO()
        assert main(["--state-dir", state, "daemon", "stop"], out=out) == EXIT_OK, out.getvalue()
        assert out.getvalue() == "swarmhd stopped\n"


@pytest.mark.integration
def test_no_daemon_without_autostart_is_a_clear_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(
        ["--state-dir", str(tmp_path / "none"), "--no-autostart", "runs"], out=io.StringIO()
    )
    assert code == EXIT_ERROR
    assert "not running" in capsys.readouterr().err


@pytest.mark.unit
def test_help_is_generated_from_the_registry() -> None:
    out = io.StringIO()
    assert main(["help"], out=out) == EXIT_OK
    for prim in load_surface().primitives:
        assert prim.name in out.getvalue()
    out = io.StringIO()
    assert main(["help", "topology.reconfigure"], out=out) == EXIT_OK
    assert "--graph STRING" in out.getvalue()


@pytest.mark.unit
def test_flags_map_to_typed_params() -> None:
    surface = load_surface()
    args = build_parser(surface).parse_args(
        [
            "evaluation.request",
            "--run",
            "r",
            "--category",
            "artifact",
            "--candidate-ids",
            "c1,c2",
            "--criteria-revision",
            "2",
            "--expected-revision",
            '{"config": 3}',
        ]
    )
    env = envelope_from_args(args, surface)
    assert env["params"] == {
        "category": "artifact",
        "candidate_ids": ["c1", "c2"],
        "criteria_revision": 2,
    }
    assert env["expected_revision"] == {"config": 3}
    budget = surface.get("budget.set")
    assert budget is not None
    cost = budget.param("max_cost_usd")
    assert cost is not None
    assert coerce_value(cost, "2.5") == 2.5
    assert coerce_value(cost, "3") == 3


@pytest.mark.unit
def test_socket_permission_error_surfaces_sandbox_diagnostic_without_autostart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import errno
    import importlib
    import socket

    cli_mod = importlib.import_module("swarmh.clients.cli.main")

    state = tmp_path / "state"
    state.mkdir()
    (state / "swarmhd.sock").write_text("", encoding="utf-8")

    spawned: list[object] = []
    monkeypatch.setattr(cli_mod, "spawn_swarmd", lambda *a, **kw: spawned.append((a, kw)))

    class _DeniedSocket:
        def connect(self, _addr: str) -> None:
            raise PermissionError(errno.EPERM, "Operation not permitted")

        def close(self) -> None:
            pass

    monkeypatch.setattr(socket, "socket", lambda *a, **kw: _DeniedSocket())
    code = main(["--state-dir", str(state), "runs"], out=io.StringIO())
    err = capsys.readouterr().err
    assert code == EXIT_ERROR
    assert "permission denied" in err.lower()
    assert "sandbox" in err.lower()
    assert spawned == []
