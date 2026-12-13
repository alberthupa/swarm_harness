"""Unit and integration tests for data-driven tool packs (`pack.yaml`, BACKLOG-1 §A, §F, §G.5)."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from swarmh.adapters.harness_codex import CodexHarnessDriver
from swarmh.adapters.session_fake import FakeSessionAdapter
from swarmh.adapters.surface import PackStore
from swarmh.clients.cli.main import EXIT_OK
from swarmh.clients.cli.main import main as cli_main
from swarmh.core.daemon.serve import LocalSwarmd
from swarmh.core.domain import RunId
from swarmh.sdk import SwarmClient


def _write_pack(root: Path, pack_id: str, yaml_body: str, guidance: str | None = None) -> Path:
    pdir = root / pack_id
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "pack.yaml").write_text(yaml_body, encoding="utf-8")
    if guidance is not None:
        gdir = pdir / "guidance"
        gdir.mkdir(parents=True, exist_ok=True)
        (gdir / "guide.md").write_text(guidance, encoding="utf-8")
    return pdir


@pytest.mark.unit
def test_three_root_precedence_and_secret_hygiene(tmp_path: Path) -> None:
    state = tmp_path / "state"
    bundled = tmp_path / "bundled"
    _write_pack(
        bundled,
        "participant",
        (
            "id: participant\n"
            "version: '1'\n"
            "mcp_servers:\n"
            "  swarmh:\n"
            "    command: swarmh-mcp\n"
            "    env_vars: [SWARMH_STATE_DIR, SWARMH_AUTH_FILE]\n"
            "guidance:\n"
            "  - file: guidance/guide.md\n"
        ),
        guidance="Bundled participant guidance.",
    )
    _write_pack(
        bundled,
        "apify",
        (
            "id: apify\n"
            "version: '1'\n"
            "mcp_servers:\n"
            "  apify:\n"
            "    command: npx\n"
            "    args: ['-y', '@apify/actors-mcp-server']\n"
            "    env:\n"
            "      APIFY_TOKEN: {from_env: APIFY_TOKEN}\n"
            "requires:\n"
            "  env: [APIFY_TOKEN]\n"
        ),
    )
    # State dir overrides bundled apify with v2
    _write_pack(
        state / "packs",
        "apify",
        (
            "id: apify\n"
            "version: '2'\n"
            "mcp_servers:\n"
            "  apify:\n"
            "    command: apify-state-bin\n"
            "    env:\n"
            "      APIFY_TOKEN: {from_env: APIFY_TOKEN}\n"
            "requires:\n"
            "  env: [APIFY_TOKEN]\n"
        ),
    )

    store = PackStore(state, bundled_dir=bundled)

    # Missing required env -> skipped with warning
    surf_no_env, warns = store.build_surface(
        run_id="r1",
        agent_id="ada",
        peers=["ada", "bo"],
        cwd="/tmp/w",
        task="objective",
        environ={},
    )
    assert "swarmh" in surf_no_env.servers
    assert "apify" not in surf_no_env.servers
    assert any("APIFY_TOKEN" in w for w in warns)

    # With APIFY_TOKEN present -> state_dir v2 wins over bundled v1
    surf_state, warns2 = store.build_surface(
        run_id="r1",
        agent_id="ada",
        peers=["ada", "bo"],
        cwd="/tmp/w",
        task="objective",
        environ={"APIFY_TOKEN": "tok-secret-999"},
    )
    assert warns2 == ()
    assert surf_state.servers["apify"].command == "apify-state-bin"
    assert surf_state.servers["apify"].env["APIFY_TOKEN"] == "tok-secret-999"
    # Secret hygiene: metadata_dict records only key names, never secret values
    meta = json.dumps(surf_state.metadata_dict())
    assert "tok-secret-999" not in meta
    assert "APIFY_TOKEN" in meta

    # Inline run config overrides state_dir v2
    surf_inline, _ = store.build_surface(
        run_id="r1",
        agent_id="ada",
        peers=["ada"],
        cwd="/tmp/w",
        task="objective",
        inline_tools={
            "apify": {
                "version": "inline-3",
                "mcp_servers": {"apify": {"command": "apify-inline-bin"}},
            }
        },
        environ={"APIFY_TOKEN": "tok-secret-999"},
    )
    assert surf_inline.servers["apify"].command == "apify-inline-bin"
    assert surf_inline.servers["apify"].pack_version == "inline-3"


@pytest.mark.unit
def test_bundled_participant_pack_loads_and_cli_pack_add_and_list_work(tmp_path: Path) -> None:
    state = tmp_path / "state"
    ext_pack = _write_pack(
        tmp_path / "src_packs",
        "custom_search",
        (
            "id: custom_search\n"
            "version: '1'\n"
            "description: Custom search MCP\n"
            "mcp_servers:\n"
            "  search:\n"
            "    command: search-mcp\n"
        ),
    )

    swarmhd = LocalSwarmd(state, session="fake").start()
    try:
        out = io.StringIO()
        code = cli_main(
            ["--state-dir", str(state), "--no-autostart", "--json", "pack", "list"],
            out=out,
        )
        assert code == EXIT_OK
        listed = json.loads(out.getvalue())["packs"]
        assert any(p["id"] == "participant" and p["source"] == "bundled" for p in listed)

        out2 = io.StringIO()
        code2 = cli_main(
            ["--state-dir", str(state), "--no-autostart", "pack", "add", str(ext_pack)],
            out=out2,
        )
        assert code2 == EXIT_OK
        assert "installed pack 'custom_search'" in out2.getvalue()

        out3 = io.StringIO()
        code3 = cli_main(
            ["--state-dir", str(state), "--no-autostart", "--json", "pack", "list"],
            out=out3,
        )
        assert code3 == EXIT_OK
        listed2 = {p["id"]: p for p in json.loads(out3.getvalue())["packs"]}
        assert listed2["custom_search"]["source"] == "state_dir"
    finally:
        swarmhd.close()


@pytest.mark.unit
def test_local_swarmd_auto_wires_participant_surface_for_real_codex_driver(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    work = tmp_path / "work"
    work.mkdir()
    sessions = FakeSessionAdapter()
    codex_driver = CodexHarnessDriver(
        harness_version="0.177.3",
        codex_home=tmp_path / "codex_home",
    )
    swarmhd = LocalSwarmd(
        state,
        session="fake",
        session_port=sessions,
        drivers={"codex": codex_driver},
    ).start()
    try:
        user_token = (swarmhd.paths.tokens / "user.token").read_text(encoding="utf-8").strip()
        with SwarmClient.connect_unix(str(swarmhd.paths.socket), token=user_token) as uclient:
            uclient.submit(
                "run_codex_surface",
                "run.create",
                {
                    "aim": "pure user objective",
                    "approval_mode": "autonomous",
                    "working_dir": str(work),
                },
            )
            reply = uclient.submit(
                "run_codex_surface",
                "agent.spawn",
                {
                    "agent_id": "codex",
                    "harness": "codex",
                    "model": "gpt-6.2-sol",
                    "options": {"permission_profile": "auto_workspace"},
                },
            )
            assert reply["status"] == "accepted"
            settings = reply["result"]["resolved_settings"]
            assert settings["mcp_enabled"] is True
            assert any('mcp_servers.swarmh.command="swarmh-mcp"' in a for a in settings["argv"])
            assert any("mcp_servers.swarmh.env_vars=" in a for a in settings["argv"])
            # Surface files materialized strictly inside state_dir, never inside work repo!
            surface_dir = state / "runs" / "run_codex_surface" / "agents" / "codex" / "surface"
            assert surface_dir.is_dir()
            assert list(work.iterdir()) == []
            # Killing agent tears down trust AND removes run-scoped surface dir
            uclient.submit("run_codex_surface", "agent.kill", {"agent_id": "codex"})
            assert not surface_dir.exists()
            proj = swarmhd.daemon.bus.state_store.projections(RunId("run_codex_surface"))
            assert proj.roster.agents["codex"].status == "exited"
    finally:
        swarmhd.close()
