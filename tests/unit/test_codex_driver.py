"""Unit tests for CodexHarnessDriver arg construction and CodexTrustJournal cleanup (M3-T5)."""

from __future__ import annotations

import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from swarm_harness.adapters.harness_codex import (
    CODEX_DEFAULT_EFFORT,
    CODEX_DEFAULT_MODEL,
    CodexHarnessDriver,
    CodexTrustJournal,
)
from swarm_harness.core.domain import (
    LABEL_SWARM_AGENT,
    LABEL_SWARM_HARNESS,
    LABEL_SWARM_RUN,
    HarnessDriverError,
    HarnessDriverPort,
    HarnessLaunchRequest,
    RunId,
)


@pytest.mark.unit
def test_codex_driver_builds_launch_args_from_descriptor_and_resolves_defaults(
    tmp_path: Path,
) -> None:
    driver = CodexHarnessDriver(
        codex_binary="codex",
        harness_version="0.174.0",
        codex_home=tmp_path / "codex_home",
    )
    assert isinstance(driver, HarnessDriverPort)
    assert driver.harness_id == "codex"
    desc = driver.capability_descriptor()
    assert desc.harness == "codex"
    assert desc.default_model == CODEX_DEFAULT_MODEL
    assert desc.supports_effort("xhigh") is True

    # Default model & effort resolution
    plan_default = driver.resolve_launch(
        HarnessLaunchRequest(
            run_id=RunId("run_c1"),
            agent_id="ada",
            model="default",
            effort=None,
            cwd="/tmp/repo-a",
            task_prompt="Inspect parser.py",
        )
    )
    assert plan_default.resolved_settings.requested_model == "default"
    assert plan_default.resolved_settings.resolved_model == CODEX_DEFAULT_MODEL
    assert plan_default.resolved_settings.requested_effort is None
    assert plan_default.resolved_settings.resolved_effort == CODEX_DEFAULT_EFFORT
    assert plan_default.resolved_settings.permission_profile == "workspace_write"
    assert plan_default.spawn_spec.argv == (
        "codex",
        "--no-daemon",
        "--model",
        CODEX_DEFAULT_MODEL,
        "-c",
        f'model_reasoning_effort="{CODEX_DEFAULT_EFFORT}"',
        "--sandbox",
        "workspace-write",
        "--ask-for-approval",
        "on-request",
        "-C",
        "/tmp/repo-a",
        "Inspect parser.py",
    )
    assert plan_default.spawn_spec.no_parent is True
    assert plan_default.spawn_spec.outlive_parent is True
    assert plan_default.spawn_spec.effective_labels() == {
        LABEL_SWARM_RUN: "run_c1",
        LABEL_SWARM_AGENT: "ada",
        LABEL_SWARM_HARNESS: "codex",
    }

    # Explicit matching settings produce identical pairing fingerprint despite different cwd/alias
    plan_explicit = driver.resolve_launch(
        HarnessLaunchRequest(
            run_id=RunId("run_c2"),
            agent_id="bo",
            model=CODEX_DEFAULT_MODEL,
            effort=CODEX_DEFAULT_EFFORT,
            permission_profile="workspace_write",
            cwd="/tmp/repo-b",
        )
    )
    assert (
        plan_default.resolved_settings.pairing_fingerprint()
        == plan_explicit.resolved_settings.pairing_fingerprint()
    )
    assert plan_default.resolved_settings.diff(plan_explicit.resolved_settings) == {}


@pytest.mark.unit
def test_codex_driver_permission_profiles_mcp_and_validation(tmp_path: Path) -> None:
    driver = CodexHarnessDriver(
        codex_binary="/usr/local/bin/codex",
        harness_version="0.174.0",
        codex_home=tmp_path / "codex_home",
    )

    plan = driver.resolve_launch(
        HarnessLaunchRequest(
            run_id=RunId("run_c3"),
            agent_id="reviewer",
            model="o3",
            effort="xhigh",
            permission_profile="read_only",
            mcp_config={"command": "swarm-agent-mcp", "args": ["--agent", "reviewer"]},
            system_prompt="Review strictly.",
            extra_options={"no_alt_screen": True},
        )
    )
    argv = plan.spawn_spec.argv
    assert argv[0] == "/usr/local/bin/codex"
    assert "--no-daemon" in argv
    assert "--model" in argv and argv[argv.index("--model") + 1] == "o3"
    assert 'model_reasoning_effort="xhigh"' in argv
    assert 'mcp_servers.swarm.command="swarm-agent-mcp"' in argv
    assert 'mcp_servers.swarm.args=["--agent", "reviewer"]' in argv
    assert 'developer_instructions="Review strictly."' in argv
    assert "--no-alt-screen" in argv
    assert "--sandbox" in argv and argv[argv.index("--sandbox") + 1] == "read-only"
    assert plan.resolved_settings.mcp_enabled is True

    # Full-access profile
    plan_full = driver.resolve_launch(
        HarnessLaunchRequest(
            run_id=RunId("run_c3"),
            agent_id="runner",
            model="o4-mini",
            effort="low",
            permission_profile="full_access",
        )
    )
    assert "--dangerously-bypass-approvals-and-sandbox" in plan_full.spawn_spec.argv

    # Unsupported effort rejected using descriptor options
    with pytest.raises(HarnessDriverError, match="Unsupported effort tier"):
        driver.resolve_launch(
            HarnessLaunchRequest(
                run_id=RunId("run_c3"),
                agent_id="bad",
                model="o3",
                effort="ludicrous",
            )
        )

    # Unsupported permission profile rejected
    with pytest.raises(HarnessDriverError, match="Unsupported permission_profile"):
        driver.resolve_launch(
            HarnessLaunchRequest(
                run_id=RunId("run_c3"),
                agent_id="bad",
                model="o3",
                permission_profile="magic",
            )
        )


@pytest.mark.unit
def test_trust_journal_refcounting_and_cleanup_preserves_user_config(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    ws_managed = tmp_path / "ws_managed"
    ws_managed.mkdir()
    ws_preexisting = tmp_path / "ws_preexisting"
    ws_preexisting.mkdir()

    # Seed user config.toml with an unrelated setting and a preexisting trusted project.
    initial_config = (
        f'model = "o3"\n\n[projects."{ws_preexisting.resolve()}"]\ntrust_level = "trusted"\n'
    )
    (codex_home / "config.toml").write_text(initial_config, encoding="utf-8")

    journal = CodexTrustJournal(codex_home=codex_home)

    # Two agents acquire leases on ws_managed -> refcount becomes 2.
    l1 = journal.acquire(run_id=RunId("run_1"), agent_id="ada", workspace_path=str(ws_managed))
    l2 = journal.acquire(run_id=RunId("run_1"), agent_id="bo", workspace_path=str(ws_managed))
    assert l1.preexisting is False
    assert l2.preexisting is False

    parsed = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
    assert parsed["model"] == "o3"
    assert parsed["projects"][str(ws_managed.resolve())]["trust_level"] == "trusted"
    assert parsed["projects"][str(ws_preexisting.resolve())]["trust_level"] == "trusted"

    # Releasing first lease keeps trust intact (refcount=1).
    assert journal.release(l1.lease_id) is True
    parsed_mid = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
    assert str(ws_managed.resolve()) in parsed_mid["projects"]

    # Releasing second lease drops refcount to 0 -> removes managed trust, keeps user config!
    assert journal.release(l2.lease_id) is True
    parsed_after = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
    assert parsed_after["model"] == "o3"
    assert str(ws_managed.resolve()) not in parsed_after.get("projects", {})
    assert parsed_after["projects"][str(ws_preexisting.resolve())]["trust_level"] == "trusted"

    # Acquiring and releasing on a preexisting trusted project NEVER removes user's trust!
    l_pre = journal.acquire(
        run_id=RunId("run_2"), agent_id="cy", workspace_path=str(ws_preexisting)
    )
    assert l_pre.preexisting is True
    assert journal.release(l_pre.lease_id) is True
    parsed_final = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
    assert parsed_final["projects"][str(ws_preexisting.resolve())]["trust_level"] == "trusted"
    assert journal.active_leases() == ()


@pytest.mark.unit
def test_trust_journal_startup_reconciliation_cleans_dead_pids_and_orphans(
    tmp_path: Path,
) -> None:
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    ws_dead = tmp_path / "ws_dead"
    ws_dead.mkdir()
    ws_live = tmp_path / "ws_live"
    ws_live.mkdir()

    alive_pids = {2002}
    journal = CodexTrustJournal(
        codex_home=codex_home,
        is_pid_alive=lambda pid: pid in alive_pids,
    )

    l_dead = journal.acquire(
        run_id=RunId("run_crashed"),
        agent_id="ghost",
        workspace_path=str(ws_dead),
        owner_pid=9999,
    )
    l_live = journal.acquire(
        run_id=RunId("run_alive"),
        agent_id="ada",
        workspace_path=str(ws_live),
        owner_pid=2002,
    )

    # Inject an orphaned managed block simulating a crash between config write and journal write.
    orphan_block = (
        "\n# >>> swarm-harness-trust:deadbeef12345678\n"
        '[projects."/tmp/orphaned_ws"]\n'
        'trust_level = "trusted"\n'
        "# <<< swarm-harness-trust:deadbeef12345678\n"
    )
    with (codex_home / "config.toml").open("a", encoding="utf-8") as fh:
        fh.write(orphan_block)

    report = journal.reconcile()
    assert l_dead.lease_id in report.removed_lease_ids
    assert str(ws_dead.resolve()) in report.cleaned_workspaces
    assert "orphan:deadbeef12345678" in report.cleaned_workspaces
    assert report.retained_workspaces == (str(ws_live.resolve()),)

    parsed = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
    assert str(ws_dead.resolve()) not in parsed.get("projects", {})
    assert "/tmp/orphaned_ws" not in parsed.get("projects", {})
    assert parsed["projects"][str(ws_live.resolve())]["trust_level"] == "trusted"

    # Reconciling with explicit active_run_ids=() also cleans inactive-run leases.
    report2 = journal.reconcile(active_run_ids=())
    assert l_live.lease_id in report2.removed_lease_ids
    assert str(ws_live.resolve()) in report2.cleaned_workspaces
    assert journal.active_leases() == ()


@pytest.mark.unit
def test_trust_journal_concurrent_advisory_locking(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    ws = tmp_path / "ws_shared"
    ws.mkdir()
    journal = CodexTrustJournal(codex_home=codex_home)

    def _worker(idx: int) -> None:
        lease = journal.acquire(
            run_id=RunId("run_conc"),
            agent_id=f"agent_{idx}",
            workspace_path=str(ws),
        )
        assert journal.release(lease.lease_id) is True

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_worker, range(24)))

    assert journal.active_leases() == ()
    text = (codex_home / "config.toml").read_text(encoding="utf-8")
    parsed = tomllib.loads(text) if text.strip() else {}
    assert str(ws.resolve()) not in parsed.get("projects", {})
