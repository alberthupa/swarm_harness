"""`hc` (herdr-core) framed JSON-RPC SessionPort adapter (M3-T3)."""

from swarm_harness.adapters.session_hc.adapter import (
    HcSessionAdapter,
    default_codex_capability_descriptor,
)
from swarm_harness.adapters.session_hc.protocol import (
    CHANNEL_RPC,
    FRAME_HEADER,
    FRAME_KIND_DATA,
    HcByteTransport,
    HcFramedClient,
    HcRpcError,
    SubprocessHcTransport,
    decode_frame_header,
    encode_frame,
)

__all__ = [
    "CHANNEL_RPC",
    "FRAME_HEADER",
    "FRAME_KIND_DATA",
    "HcByteTransport",
    "HcFramedClient",
    "HcRpcError",
    "HcSessionAdapter",
    "SubprocessHcTransport",
    "decode_frame_header",
    "default_codex_capability_descriptor",
    "encode_frame",
]
