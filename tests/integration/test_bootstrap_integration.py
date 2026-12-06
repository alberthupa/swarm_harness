"""Bootstrap integration smoke test verifying installed distribution wiring."""

from __future__ import annotations

import importlib


def test_all_top_level_hexagon_packages_importable() -> None:
    packages = [
        "swarm_harness",
        "swarm_harness.core.domain",
        "swarm_harness.core.kernel",
        "swarm_harness.core.planes.execution",
        "swarm_harness.core.planes.control",
        "swarm_harness.core.planes.evaluation",
        "swarm_harness.core.learning",
        "swarm_harness.core.api",
        "swarm_harness.core.daemon",
        "swarm_harness.plugins",
        "swarm_harness.adapters",
        "swarm_harness.clients",
    ]
    for pkg in packages:
        assert importlib.import_module(pkg) is not None
