"""Control wire codec: 4-byte length-prefixed JSON-RPC frames (M8-T1, ADR 0017)."""

from __future__ import annotations

import pytest

from swarm_harness.sdk.wire import (
    MAX_FRAME_BYTES,
    FrameDecoder,
    WireError,
    encode_message,
    error_response,
    request,
)


@pytest.mark.unit
def test_frames_round_trip_across_arbitrary_chunking() -> None:
    messages = [request(i, "command.submit", {"n": i, "text": "é" * i}) for i in range(1, 6)]
    stream = b"".join(encode_message(m) for m in messages)
    for step in (1, 3, 7, len(stream)):
        decoder = FrameDecoder()
        out = []
        for start in range(0, len(stream), step):
            out.extend(decoder.feed(stream[start : start + step]))
        assert out == messages


@pytest.mark.unit
def test_oversized_and_malformed_frames_are_rejected() -> None:
    with pytest.raises(WireError):
        FrameDecoder().feed((MAX_FRAME_BYTES + 1).to_bytes(4, "big"))
    with pytest.raises(WireError):
        FrameDecoder().feed((3).to_bytes(4, "big") + b"{x}")
    with pytest.raises(WireError):
        FrameDecoder().feed((2).to_bytes(4, "big") + b"[]")


@pytest.mark.unit
def test_error_response_shape() -> None:
    assert error_response(7, -32601, "nope") == {
        "jsonrpc": "2.0",
        "id": 7,
        "error": {"code": -32601, "message": "nope"},
    }
