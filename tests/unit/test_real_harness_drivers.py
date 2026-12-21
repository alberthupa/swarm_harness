"""Unit & contract tests for Claude, Agy, OpenCode, and Pi harness drivers (ADR 0022)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from swarmh.adapters.harness_agy import AgyHarnessDriver, AgyTrustJournal
from swarmh.adapters.harness_claude import ClaudeHarnessDriver
from swarmh.adapters.harness_opencode import OpenCodeHarnessDriver
from swarmh.adapters.harness_pi import PiHarnessDriver
from swarmh.adapters.session_hc.protocol import HcRpcError, translate_hc_error
from swarmh.core.domain import (
    Actor,
    ActorKind,
    Event,
    EventId,
    HarnessDriverError,
    HarnessDriverPort,
    HarnessLaunchRequest,
    RunId,
    SessionNotReadyError,
)
from swarmh.plugins.interaction.independent_exploration import _is_deadline_event


@pytest.mark.unit
def test_claude_driver_resolves_launch_and_profiles(tmp_path: Path) -> None:
    driver = ClaudeHarnessDriver(claude_binary="claude", harness_version="2.1.339")
    assert isinstance(driver, HarnessDriverPort)
    assert driver.harness_id == "claude"
    assert driver.capability_descriptor().harness_version == "2.1.339"

    plan = driver.resolve_launch(
        HarnessLaunchRequest(
            run_id=RunId("run_claude"),
            agent_id="ada",
            model="default",
            effort="max",
            cwd=str(tmp_path),
            permission_profile="auto_workspace",
            system_prompt="You are ada.",
            task_prompt="Solve day 1.",
        )
    )
    assert plan.resolved_settings.resolved_model == "claude-opus-5-5"
    assert plan.resolved_settings.resolved_effort == "max"
    assert plan.spawn_spec.argv == (
        "claude",
        "--model",
        "claude-opus-5-5",
        "--effort",
        "max",
        "--permission-mode",
        "auto",
        "--append-system-prompt",
        "You are ada.",
        "Solve day 1.",
    )
    assert plan.spawn_spec.cwd == str(tmp_path)

    with pytest.raises(HarnessDriverError, match="effort"):
        driver.resolve_launch(
            HarnessLaunchRequest(run_id=RunId("r"), agent_id="ada", effort="bogus")
        )
    with pytest.raises(HarnessDriverError, match="permission_profile"):
        driver.resolve_launch(
            HarnessLaunchRequest(run_id=RunId("r"), agent_id="ada", permission_profile="nope")
        )


@pytest.mark.unit
def test_agy_driver_resolves_launch_and_trust_journal_lifecycle(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    existing_dir = str((tmp_path / "preexisting").resolve())
    settings.write_text(
        json.dumps({"theme": "dark", "trustedWorkspaces": [existing_dir]}) + "\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "work"
    workspace.mkdir()

    alive_pids = {1111}
    driver = AgyHarnessDriver(
        agy_binary="agy",
        harness_version="1.5.26",
        settings_path=settings,
        is_pid_alive=lambda pid: pid in alive_pids,
    )
    assert isinstance(driver, HarnessDriverPort)
    assert driver.harness_id == "agy"

    plan = driver.resolve_launch(
        HarnessLaunchRequest(
            run_id=RunId("run_agy"),
            agent_id="di",
            model="default",
            effort="xhigh",
            cwd=str(workspace),
            permission_profile="full_access",
            system_prompt="System note.",
            task_prompt="Solve day 1.",
        )
    )
    assert plan.resolved_settings.resolved_model == "gemini-4-neon-high"
    assert "--dangerously-skip-permissions" in plan.spawn_spec.argv
    assert "--prompt-interactive" in plan.spawn_spec.argv
    assert plan.spawn_spec.argv[-1] == "System note.\n\nSolve day 1."

    # Reference-counted trust acquisition & release preserves pre-existing entries.
    l1 = driver.setup_trust(run_id=RunId("run_a"), agent_id="di1", workspace_path=str(workspace))
    l2 = driver.setup_trust(run_id=RunId("run_b"), agent_id="di2", workspace_path=str(workspace))
    saved = json.loads(settings.read_text(encoding="utf-8"))
    assert saved["theme"] == "dark"
    assert existing_dir in saved["trustedWorkspaces"]
    assert str(workspace.resolve()) in saved["trustedWorkspaces"]

    driver.teardown_trust(l1)
    saved_mid = json.loads(settings.read_text(encoding="utf-8"))
    assert str(workspace.resolve()) in saved_mid["trustedWorkspaces"]

    driver.teardown_trust(l2)
    saved_end = json.loads(settings.read_text(encoding="utf-8"))
    assert str(workspace.resolve()) not in saved_end["trustedWorkspaces"]
    assert existing_dir in saved_end["trustedWorkspaces"]

    # Dead-PID reconciliation cleans orphaned entries.
    journal = AgyTrustJournal(
        settings_path=settings,
        is_pid_alive=lambda pid: pid in alive_pids,
    )
    stale = journal.acquire(
        run_id=RunId("run_dead"),
        agent_id="di3",
        workspace_path=str(workspace),
        owner_pid=9999,
    )
    report = journal.reconcile(active_run_ids=(RunId("run_dead"),))
    assert stale.lease_id in report.removed_lease_ids
    assert str(workspace.resolve()) in report.cleaned_workspaces
    assert (
        str(workspace.resolve()) not in json.loads(settings.read_text("utf-8"))["trustedWorkspaces"]
    )


@pytest.mark.unit
def test_opencode_and_pi_drivers_resolve_launch(tmp_path: Path) -> None:
    oc = OpenCodeHarnessDriver(opencode_binary="opencode", harness_version="1.19.6")
    assert isinstance(oc, HarnessDriverPort)
    oc_plan = oc.resolve_launch(
        HarnessLaunchRequest(
            run_id=RunId("run_oc"),
            agent_id="ev",
            model="default",
            cwd=str(tmp_path),
            permission_profile="auto_workspace",
            task_prompt="Solve day 1.",
        )
    )
    assert oc_plan.spawn_spec.argv[:5] == (
        "opencode",
        "--mini",
        "--model",
        "openrouter/~deepseek/deepseek-flash-latest",
        "--auto",
    )
    assert oc_plan.spawn_spec.argv[-2:] == ("--prompt", "Solve day 1.")

    assert "OPENCODE_PERMISSION" not in oc_plan.spawn_spec.env
    full = oc.resolve_launch(
        HarnessLaunchRequest(run_id=RunId("r"), agent_id="a", permission_profile="full_access")
    )
    assert json.loads(full.spawn_spec.env["OPENCODE_PERMISSION"]) == {
        "*": "allow",
        "external_directory": "allow",
    }

    pi = PiHarnessDriver(pi_binary="pi", harness_version="0.87.1")
    assert isinstance(pi, HarnessDriverPort)
    pi_plan = pi.resolve_launch(
        HarnessLaunchRequest(
            run_id=RunId("run_pi"),
            agent_id="pi1",
            model="google/gemini-2.5-pro",
            effort="high",
            cwd=str(tmp_path),
            permission_profile="read_only",
            system_prompt="Be concise.",
            task_prompt="Solve day 1.",
        )
    )
    assert pi_plan.spawn_spec.argv == (
        "pi",
        "--model",
        "google/gemini-2.5-pro",
        "--thinking",
        "high",
        "--tools",
        "read,grep,find,ls",
        "--append-system-prompt",
        "Be concise.",
        "Solve day 1.",
    )


@pytest.mark.unit
def test_hc_unavailable_translates_to_not_ready_and_health_watch_is_not_phase_timeout() -> None:
    err = HcRpcError(
        method="terminal.send",
        code=-32000,
        message="t1 is still starting: its output has not settled",
        kind="unavailable",
    )
    translated = translate_hc_error(err, session_id="t1")
    assert isinstance(translated, SessionNotReadyError)

    health_tick = Event(
        event_id=EventId("ev_1"),
        run_id=RunId("r"),
        seq=1,
        timestamp="2026-12-08T00:00:00Z",
        actor=Actor(kind=ActorKind.SERVICE, id="scheduler"),
        type="deadline.reached",
        payload={"kind": "health_watch", "timer_id": "health_watch"},
    )
    phase_timeout = Event(
        event_id=EventId("ev_2"),
        run_id=RunId("r"),
        seq=2,
        timestamp="2026-12-08T00:00:01Z",
        actor=Actor(kind=ActorKind.SERVICE, id="scheduler"),
        type="deadline.reached",
        payload={"kind": "phase_timeout", "timer_id": "phase_1"},
    )
    assert _is_deadline_event(health_tick) is False
    assert _is_deadline_event(phase_timeout) is True


@pytest.mark.unit
def test_harness_version_detectors_return_unknown_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from swarmh.adapters.harness_agy.driver import detect_agy_version
    from swarmh.adapters.harness_claude.driver import detect_claude_version
    from swarmh.adapters.harness_codex.driver import detect_codex_version
    from swarmh.adapters.harness_opencode.driver import detect_opencode_version
    from swarmh.adapters.harness_pi.driver import detect_pi_version

    def _timeout(*args: object, **kwargs: object) -> object:
        del args, kwargs
        raise subprocess.TimeoutExpired(cmd=["bin", "--version"], timeout=3.0)

    monkeypatch.setattr(subprocess, "run", _timeout)
    assert detect_codex_version("codex") == "unknown"
    assert detect_claude_version("claude") == "unknown"
    assert detect_agy_version("agy") == "unknown"
    assert detect_opencode_version("opencode") == "unknown"
    assert detect_pi_version("pi") == "unknown"
