"""Shared SessionPort adapter contract tests for FakeSessionAdapter and HcSessionAdapter."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from swarm_harness.adapters.session_fake import FakeSessionAdapter, FakeSessionScript
from swarm_harness.adapters.session_hc import HcSessionAdapter
from swarm_harness.core.domain import RunId, SessionSpawnSpec, SessionState
from tests.contract.mock_hc_server import MockHcFramedServer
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


def _make_fake_context() -> SessionConformanceContext:
    adapter = FakeSessionAdapter()

    def make_echo_spec(run_id: RunId, agent_id: str) -> SessionSpawnSpec:
        adapter.register_script(agent_id, FakeSessionScript(initial_state=SessionState.IDLE))
        return SessionSpawnSpec(
            run_id=run_id,
            agent_id=agent_id,
            harness="fake",
            argv=("fake-harness", "--echo"),
        )

    def make_working_spec(run_id: RunId, agent_id: str) -> SessionSpawnSpec:
        adapter.register_script(agent_id, FakeSessionScript(initial_state=SessionState.WORKING))
        return SessionSpawnSpec(
            run_id=run_id,
            agent_id=agent_id,
            harness="fake",
            argv=("fake-harness", "--working"),
        )

    def make_blocked_spec(run_id: RunId, agent_id: str) -> SessionSpawnSpec:
        adapter.register_script(
            agent_id,
            FakeSessionScript(
                initial_state=SessionState.BLOCKED,
                initial_blocked_kind="permission",
                initial_message="Approve shell command?",
            ),
        )
        return SessionSpawnSpec(
            run_id=run_id,
            agent_id=agent_id,
            harness="fake",
            argv=("fake-harness", "--blocked"),
        )

    def release_working(session_id: str) -> None:
        adapter.simulate_idle(session_id)

    return SessionConformanceContext(
        port=adapter,
        expected_harness="fake",
        make_echo_spec=make_echo_spec,
        make_working_spec=make_working_spec,
        make_blocked_spec=make_blocked_spec,
        release_working_session=release_working,
    )


def _make_hc_wire_context() -> tuple[
    SessionConformanceContext, HcSessionAdapter, MockHcFramedServer
]:
    server = MockHcFramedServer()
    adapter = HcSessionAdapter(transport=server.client_transport)

    def make_echo_spec(run_id: RunId, agent_id: str) -> SessionSpawnSpec:
        return SessionSpawnSpec(
            run_id=run_id,
            agent_id=agent_id,
            harness="codex",
            argv=("codex", "--echo"),
        )

    def make_working_spec(run_id: RunId, agent_id: str) -> SessionSpawnSpec:
        return SessionSpawnSpec(
            run_id=run_id,
            agent_id=agent_id,
            harness="codex",
            argv=("codex", "--working"),
        )

    def make_blocked_spec(run_id: RunId, agent_id: str) -> SessionSpawnSpec:
        return SessionSpawnSpec(
            run_id=run_id,
            agent_id=agent_id,
            harness="codex",
            argv=("codex", "--blocked"),
        )

    def release_working(session_id: str) -> None:
        server.set_terminal_status(session_id, "idle")

    ctx = SessionConformanceContext(
        port=adapter,
        expected_harness="codex",
        make_echo_spec=make_echo_spec,
        make_working_spec=make_working_spec,
        make_blocked_spec=make_blocked_spec,
        release_working_session=release_working,
    )
    return ctx, adapter, server


@pytest.fixture(params=["fake", "hc_wire"])
def session_ctx(request: pytest.FixtureRequest) -> Iterator[SessionConformanceContext]:
    if request.param == "fake":
        yield _make_fake_context()
        return
    if request.param == "hc_wire":
        ctx, adapter, server = _make_hc_wire_context()
        try:
            yield ctx
        finally:
            adapter.close()
            server.close()
        return
    msg = f"Unknown session adapter param: {request.param}"
    raise ValueError(msg)


@pytest.mark.contract
def test_session_protocol_compliance(session_ctx: SessionConformanceContext) -> None:
    assert_protocol_compliance(session_ctx)


@pytest.mark.contract
def test_session_spawn_labels_durability_and_listing(
    session_ctx: SessionConformanceContext,
) -> None:
    assert_spawn_labels_durability_and_listing(session_ctx)


@pytest.mark.contract
def test_session_send_and_read_output(session_ctx: SessionConformanceContext) -> None:
    assert_send_and_read_output(session_ctx)


@pytest.mark.contract
def test_session_interrupt_stop_and_unknown_errors(
    session_ctx: SessionConformanceContext,
) -> None:
    assert_interrupt_stop_and_unknown_errors(session_ctx)


@pytest.mark.contract
def test_session_turn_gated_send_and_blocked_refusal(
    session_ctx: SessionConformanceContext,
) -> None:
    assert_turn_gated_send_and_blocked_refusal(session_ctx)


@pytest.mark.contract
def test_session_subscribe_ordered_and_scoped_by_run(
    session_ctx: SessionConformanceContext,
) -> None:
    assert_subscribe_ordered_and_scoped_by_run(session_ctx)


@pytest.mark.contract
def test_session_capability_descriptor_populated(
    session_ctx: SessionConformanceContext,
) -> None:
    assert_capability_descriptor_populated(session_ctx)
