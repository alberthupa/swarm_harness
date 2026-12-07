"""Client SDK for the swarmd control wire protocol (arch §14, §15: clients use only this).

Imports nothing else from `swarm_harness`, so a client package (CLI, TUI, operator agent, a
future non-Python client generator) depends on the wire protocol and the generated registry
surface only.
"""

from swarm_harness.sdk.client import Subscription, SwarmClient, new_command_ids
from swarm_harness.sdk.wire import PROTOCOL_VERSION, RpcError

__all__ = ["PROTOCOL_VERSION", "RpcError", "Subscription", "SwarmClient", "new_command_ids"]
