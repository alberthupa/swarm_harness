"""Topology dimension plugins (arch_summary.md §9, §10.3, §17.1)."""

from swarm_harness.plugins.topology.builtin import (
    BuiltinTopologyPlugin,
    create_all_topology_plugins,
    create_v1_topology_plugins,
)

__all__ = [
    "BuiltinTopologyPlugin",
    "create_all_topology_plugins",
    "create_v1_topology_plugins",
]
