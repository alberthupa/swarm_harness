"""Pure unit tests for `hc` binary framing, error translation, and wire payloads (M3-T3)."""

from __future__ import annotations

import pytest

from swarm_harness.adapters.session_hc import (
    CHANNEL_RPC,
    FRAME_HEADER,
    FRAME_KIND_DATA,
    HcRpcError,
    HcSessionAdapter,
    decode_frame_header,
    default_codex_capability_descriptor,
    encode_frame,
)
from swarm_harness.adapters.session_hc.protocol import translate_hc_error
from swarm_harness.core.domain import (
    LABEL_SWARM_AGENT,
    LABEL_SWARM_HARNESS,
    LABEL_SWARM_RUN,
    ExternalTargetState,
    PendingEffect,
    ReconciliationProbe,
    RunId,
    SessionBlockedError,
    SessionError,
    SessionNotFoundError,
    SessionNotReadyError,
    SessionSpawnSpec,
    SessionTransportError,
)
from tests.contract.mock_hc_server import MockHcFramedServer


@pytest.mark.unit
def test_hc_frame_encode_decode_round_trip() -> None:
    payload = b'{"jsonrpc":"2.0","id":2,"method":"terminal.list","params":{}}'
    frame = encode_frame(CHANNEL_RPC, FRAME_KIND_DATA, payload)
    assert len(frame) == FRAME_HEADER.size + len(payload)
    ch, kind, length = decode_frame_header(frame[: FRAME_HEADER.size])
    assert (ch, kind, length) == (0, 0, len(payload))
    assert frame[FRAME_HEADER.size :] == payload

    ev_frame = encode_frame(7, FRAME_KIND_DATA, b"{}\n")
    assert decode_frame_header(ev_frame[: FRAME_HEADER.size]) == (7, 0, 3)

    with pytest.raises(SessionTransportError):
        decode_frame_header(b"\x00\x01")


@pytest.mark.unit
def test_hc_rpc_error_translation_maps_known_kinds() -> None:
    not_found = translate_hc_error(
        HcRpcError(method="terminal.get", code=-32000, message="missing", kind="not_found"),
        session_id="t9",
    )
    assert isinstance(not_found, SessionNotFoundError)

    blocked = translate_hc_error(
        HcRpcError(method="terminal.send", code=-32000, message="blocked", kind="blocked"),
        session_id="t9",
    )
    assert isinstance(blocked, SessionBlockedError)

    not_ready = translate_hc_error(
        HcRpcError(
            method="terminal.send",
            code=-32000,
            message="working",
            kind="status_mismatch",
        ),
        session_id="t9",
    )
    assert isinstance(not_ready, SessionNotReadyError)

    finished = translate_hc_error(
        HcRpcError(method="terminal.send", code=-32000, message="done", kind="finished"),
        session_id="t9",
    )
    assert isinstance(finished, SessionError)
    assert not isinstance(finished, SessionNotFoundError)


@pytest.mark.unit
def test_hc_adapter_enforces_labels_outlive_parent_no_parent_and_reconciliation_probe() -> None:
    server = MockHcFramedServer()
    adapter = HcSessionAdapter(transport=server.client_transport)
    try:
        assert isinstance(adapter, ReconciliationProbe)
        assert adapter.capability_descriptor("codex") == default_codex_capability_descriptor()

        run_id = RunId("run_wire_1")
        sid = adapter.spawn(
            SessionSpawnSpec(
                run_id=run_id,
                agent_id="ada",
                harness="codex",
                argv=("codex", "--no-daemon"),
                cwd="/tmp/work",
                env={"SWARM_AGENT": "ada"},
            )
        )
        assert len(server.recorded_run_params) == 1
        sent = server.recorded_run_params[0]
        assert sent["no_parent"] is True
        assert sent["outlive_parent"] is True
        assert sent["no_notify"] is True
        assert sent["labels"] == {
            LABEL_SWARM_RUN: "run_wire_1",
            LABEL_SWARM_AGENT: "ada",
            LABEL_SWARM_HARNESS: "codex",
        }
        assert sent["cwd"] == "/tmp/work"
        assert sent["env"] == {"SWARM_AGENT": "ada"}

        eff = PendingEffect(
            effect_id="eff_spawn_ada",
            run_id=run_id,
            at_seq=2,
            kind="session.spawn",
            target_id="ada",
        )
        assert adapter.inspect(eff) is ExternalTargetState.ACTIVE
        adapter.stop(sid, remove=False)
        assert adapter.inspect(eff) is ExternalTargetState.COMPLETED
        adapter.stop(sid, remove=True)
        assert adapter.inspect(eff) is ExternalTargetState.NOT_FOUND
    finally:
        adapter.close()
        server.close()
