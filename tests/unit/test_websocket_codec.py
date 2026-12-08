"""RFC 6455 codec + HTTP head parsing for the loopback web endpoint (M11-T1). Pure, no I/O."""

from __future__ import annotations

import json
import struct

import pytest

from swarm_harness.adapters.control_websocket import parse_request_head
from swarm_harness.sdk.websocket import (
    CLOSE_INVALID_PAYLOAD,
    CLOSE_TOO_BIG,
    CLOSE_UNSUPPORTED,
    OP_BINARY,
    OP_CLOSE,
    OP_CONTINUATION,
    OP_PING,
    OP_TEXT,
    WebSocketError,
    WsDecoder,
    WsMessage,
    accept_key,
    encode_close,
    encode_frame,
    encode_text,
)
from swarm_harness.sdk.wire import encode_message, request

pytestmark = pytest.mark.unit


def _fragment(opcode: int, payload: bytes, *, fin: bool, mask: bool = True) -> bytes:
    frame = bytearray(encode_frame(opcode, payload, mask=mask))
    if not fin:
        frame[0] &= 0x7F
    return bytes(frame)


def test_accept_key_matches_the_rfc_example() -> None:
    assert accept_key("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="


@pytest.mark.parametrize("size", [0, 1, 125, 126, 65535, 65536, 200_000])
@pytest.mark.parametrize("mask", [True, False])
def test_frames_round_trip_at_every_length_encoding(size: int, mask: bool) -> None:
    payload = bytes(i % 251 for i in range(size))
    decoder = WsDecoder(expect_masked=mask)
    assert decoder.feed(encode_frame(OP_BINARY, payload, mask=mask)) == [
        WsMessage(OP_BINARY, payload)
    ]


def test_decoder_is_incremental_byte_by_byte() -> None:
    frame = encode_text({"jsonrpc": "2.0", "id": 1, "method": "runs.list"}, mask=True)
    decoder = WsDecoder(expect_masked=True)
    out: list[WsMessage] = []
    for byte in frame:
        out += decoder.feed(bytes([byte]))
    assert [m.json() for m in out] == [{"jsonrpc": "2.0", "id": 1, "method": "runs.list"}]


def test_text_frame_carries_the_same_json_body_as_the_socket_frame() -> None:
    """Sibling transports: the WebSocket body *is* the length-prefixed socket body."""
    message = request(7, "events.subscribe", {"run_id": "r1", "after_seq": 3})
    socket_body = encode_message(message)[4:]
    (msg,) = WsDecoder(expect_masked=False).feed(encode_text(message))
    assert msg.payload == socket_body


def test_fragmented_message_with_interleaved_ping_is_reassembled() -> None:
    body = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "registry.describe"}).encode()
    stream = (
        _fragment(OP_TEXT, body[:5], fin=False)
        + _fragment(OP_PING, b"hb", fin=True)
        + _fragment(OP_CONTINUATION, body[5:20], fin=False)
        + _fragment(OP_CONTINUATION, body[20:], fin=True)
    )
    out = WsDecoder(expect_masked=True).feed(stream)
    assert [m.opcode for m in out] == [OP_PING, OP_TEXT]
    assert out[1].json()["method"] == "registry.describe"


def test_close_frame_exposes_its_code() -> None:
    (msg,) = WsDecoder(expect_masked=True).feed(encode_close(1001, "bye", mask=True))
    assert msg.opcode == OP_CLOSE
    assert msg.close_code == 1001


@pytest.mark.parametrize(
    ("stream", "expect_masked", "fragment"),
    [
        (encode_frame(OP_TEXT, b"{}", mask=False), True, "must be masked"),
        (encode_frame(OP_TEXT, b"{}", mask=True), False, "must be masked"),
        (bytes([0x80 | 0x40 | OP_TEXT, 0x80]) + b"\0\0\0\0", True, "reserved bits"),
        (encode_frame(0x3, b"", mask=True), True, "unknown opcode"),
        (_fragment(OP_CONTINUATION, b"x", fin=True), True, "without a message"),
        (_fragment(OP_PING, b"x", fin=False), True, "control frames"),
        (
            _fragment(OP_TEXT, b"a", fin=False) + _fragment(OP_TEXT, b"b", fin=True),
            True,
            "inside a fragmented",
        ),
    ],
)
def test_protocol_violations_are_refused(stream: bytes, expect_masked: bool, fragment: str) -> None:
    with pytest.raises(WebSocketError, match=fragment):
        WsDecoder(expect_masked=expect_masked).feed(stream)


def test_oversized_frames_and_messages_are_refused_before_buffering() -> None:
    header_only = bytes([0x80 | OP_TEXT, 0x80 | 127]) + struct.pack(">Q", 1 << 40)
    with pytest.raises(WebSocketError) as exc:
        WsDecoder(expect_masked=True).feed(header_only)
    assert exc.value.close_code == CLOSE_TOO_BIG

    decoder = WsDecoder(expect_masked=True, max_message=10)
    decoder.feed(_fragment(OP_TEXT, b"123456", fin=False))
    with pytest.raises(WebSocketError) as exc:
        decoder.feed(_fragment(OP_CONTINUATION, b"789012", fin=True))
    assert exc.value.close_code == CLOSE_TOO_BIG


def test_json_payload_errors_carry_close_codes() -> None:
    with pytest.raises(WebSocketError) as exc:
        WsMessage(OP_TEXT, b"[1, 2]").json()
    assert exc.value.close_code == CLOSE_INVALID_PAYLOAD
    with pytest.raises(WebSocketError) as exc:
        WsMessage(OP_TEXT, b"\xff").json()
    assert exc.value.close_code == CLOSE_INVALID_PAYLOAD
    with pytest.raises(WebSocketError) as exc:
        WsMessage(OP_BINARY, b"{}").json()
    assert exc.value.close_code == CLOSE_UNSUPPORTED


def test_control_frames_cannot_exceed_125_bytes() -> None:
    with pytest.raises(WebSocketError):
        encode_frame(OP_PING, b"x" * 126)


def test_request_head_parsing() -> None:
    req = parse_request_head(
        b"GET /rpc?x=1 HTTP/1.1\r\nHost: 127.0.0.1:9\r\nUpgrade: websocket\r\n"
        b"Sec-WebSocket-Key:  abc== "
    )
    assert (req.method, req.path, req.version) == ("GET", "/rpc?x=1", "HTTP/1.1")
    assert req.header("upgrade") == "websocket"
    assert req.header("SEC-WEBSOCKET-KEY") == "abc=="
    assert req.header("origin") == ""


@pytest.mark.parametrize(
    "raw", [b"GARBAGE", b"GET / HTTP/2\r\n", b"GET /\r\n", b"GET / HTTP/1.1\r\nNoColon"]
)
def test_malformed_request_heads_are_refused(raw: bytes) -> None:
    with pytest.raises(ValueError):
        parse_request_head(raw)
