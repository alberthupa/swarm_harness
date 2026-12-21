"""Tagged integration/e2e SessionPort conformance kit against a real local `hc` daemon (M3-T3).

Run explicitly via `task test:e2e` (skipped cleanly if `hc` is not on PATH).
Uses lightweight local Python/sh scripts (no live LLM models).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from swarmh.adapters.session_hc import HcSessionAdapter
from swarmh.core.domain import RunId, SessionSpawnSpec
from tests.contract.session_conformance import (
    SessionConformanceContext,
    assert_capability_descriptor_populated,
    assert_interrupt_stop_and_unknown_errors,
    assert_protocol_compliance,
    assert_send_and_read_output,
    assert_spawn_labels_durability_and_listing,
    assert_subscribe_ordered_and_scoped_by_run,
    assert_turn_gated_send_and_blocked_refusal,
)

HC_AVAILABLE = shutil.which("hc") is not None

_WORKING_OSC_SCRIPT = (
    "import pathlib, sys, time\n"
    "flag = pathlib.Path(sys.argv[1])\n"
    "sys.stdout.write('\\x1b]7501;state=working\\x07')\n"
    "sys.stdout.flush()\n"
    "while not flag.exists():\n"
    "    time.sleep(0.03)\n"
    "sys.stdout.write('\\x1b]7501;state=idle\\x07')\n"
    "sys.stdout.flush()\n"
    "for line in sys.stdin:\n"
    "    sys.stdout.write('GOT:' + line)\n"
    "    sys.stdout.flush()\n"
)

_BLOCKED_OSC_SCRIPT = (
    "import sys, time\n"
    "sys.stdout.write('\\x1b]7501;state=blocked\\x07')\n"
    "sys.stdout.flush()\n"
    "time.sleep(30)\n"
)


@pytest.fixture
def real_hc_ctx(tmp_path: Path) -> Iterator[SessionConformanceContext]:
    if not HC_AVAILABLE:
        pytest.skip("hc binary not found on PATH")

    # Keep XDG_RUNTIME_DIR short so Linux Unix domain sockets stay well under 108 bytes.
    hc_home = Path(tempfile.mkdtemp(prefix="hc_", dir="/tmp"))
    env = {
        "HOME": str(hc_home),
        "XDG_STATE_HOME": str(hc_home),
        "XDG_RUNTIME_DIR": str(hc_home),
        "XDG_CONFIG_HOME": str(hc_home),
    }

    adapter = HcSessionAdapter(hc_binary="hc", env=env)
    flag_paths: dict[str, Path] = {}
    pending_flags: list[Path] = []

    def make_echo_spec(run_id: RunId, agent_id: str) -> SessionSpawnSpec:
        return SessionSpawnSpec(
            run_id=run_id,
            agent_id=agent_id,
            harness="codex",
            argv=("/bin/sh", "-c", "echo READY; cat"),
            cwd=str(tmp_path),
        )

    def make_working_spec(run_id: RunId, agent_id: str) -> SessionSpawnSpec:
        flag = tmp_path / f"release_{run_id}_{agent_id}_{len(pending_flags)}.flag"
        pending_flags.append(flag)
        return SessionSpawnSpec(
            run_id=run_id,
            agent_id=agent_id,
            harness="codex",
            argv=(sys.executable, "-c", _WORKING_OSC_SCRIPT, str(flag)),
            cwd=str(tmp_path),
        )

    def make_blocked_spec(run_id: RunId, agent_id: str) -> SessionSpawnSpec:
        return SessionSpawnSpec(
            run_id=run_id,
            agent_id=agent_id,
            harness="codex",
            argv=(sys.executable, "-c", _BLOCKED_OSC_SCRIPT),
            cwd=str(tmp_path),
        )

    def release_working(session_id: str) -> None:
        # Touch the flag file corresponding to the most recently spawned working session.
        _ = session_id
        for flag in list(pending_flags):
            flag.write_text("idle\n", encoding="utf-8")
        for flag in flag_paths.values():
            flag.write_text("idle\n", encoding="utf-8")

    try:
        yield SessionConformanceContext(
            port=adapter,
            expected_harness="codex",
            make_echo_spec=make_echo_spec,
            make_working_spec=make_working_spec,
            make_blocked_spec=make_blocked_spec,
            release_working_session=release_working,
            wait_for_state_timeout_s=5.0,
        )
    finally:
        adapter.close()
        subprocess.run(
            ["hc", "server", "stop"],
            env={**os.environ, **env},
            capture_output=True,
            check=False,
        )
        shutil.rmtree(hc_home, ignore_errors=True)


@pytest.mark.e2e
def test_real_hc_protocol_compliance(real_hc_ctx: SessionConformanceContext) -> None:
    assert_protocol_compliance(real_hc_ctx)


@pytest.mark.e2e
def test_real_hc_spawn_labels_durability_and_listing(
    real_hc_ctx: SessionConformanceContext,
) -> None:
    assert_spawn_labels_durability_and_listing(real_hc_ctx)


@pytest.mark.e2e
def test_real_hc_send_and_read_output(real_hc_ctx: SessionConformanceContext) -> None:
    assert_send_and_read_output(real_hc_ctx)


@pytest.mark.e2e
def test_real_hc_interrupt_stop_and_unknown_errors(
    real_hc_ctx: SessionConformanceContext,
) -> None:
    assert_interrupt_stop_and_unknown_errors(real_hc_ctx)


@pytest.mark.e2e
def test_real_hc_turn_gated_send_and_blocked_refusal(
    real_hc_ctx: SessionConformanceContext,
) -> None:
    assert_turn_gated_send_and_blocked_refusal(real_hc_ctx)


@pytest.mark.e2e
def test_real_hc_subscribe_ordered_and_scoped_by_run(
    real_hc_ctx: SessionConformanceContext,
) -> None:
    assert_subscribe_ordered_and_scoped_by_run(real_hc_ctx)


@pytest.mark.e2e
def test_real_hc_capability_descriptor_populated(real_hc_ctx: SessionConformanceContext) -> None:
    assert_capability_descriptor_populated(real_hc_ctx)


@pytest.mark.e2e
def test_real_hc_subscribe_delivers_working_and_idle_status_events(
    real_hc_ctx: SessionConformanceContext,
) -> None:
    import threading

    from swarmh.core.domain import SessionEventKind, SessionState

    run_id = RunId("run_real_hc_status_stream")
    sub = real_hc_ctx.port.subscribe(run_id)
    seen_states: list[SessionState] = []
    done = threading.Event()

    def _consume() -> None:
        try:
            for ev in sub:
                if ev.kind is SessionEventKind.STATUS and ev.state is not None:
                    seen_states.append(ev.state)
                    if SessionState.WORKING in seen_states and SessionState.IDLE in seen_states:
                        done.set()
                        break
        except Exception:
            done.set()

    consumer = threading.Thread(target=_consume, daemon=True)
    consumer.start()
    sid = real_hc_ctx.port.spawn(real_hc_ctx.make_working_spec(run_id, "status_agent"))
    try:
        from tests.contract.session_conformance import wait_until

        assert wait_until(
            lambda: SessionState.WORKING in seen_states,
            timeout_s=real_hc_ctx.wait_for_state_timeout_s,
        ), f"Expected WORKING status event from hc subscribe, saw {seen_states}"
        real_hc_ctx.release_working_session(sid)
        assert done.wait(timeout=real_hc_ctx.wait_for_state_timeout_s), (
            f"Expected IDLE status event after release, saw {seen_states}"
        )
        assert SessionState.WORKING in seen_states
        assert SessionState.IDLE in seen_states
    finally:
        sub.close()
        consumer.join(timeout=2.0)
        real_hc_ctx.port.stop(sid, remove=True)
