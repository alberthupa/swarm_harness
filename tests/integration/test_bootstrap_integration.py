"""Bootstrap integration smoke test verifying installed distribution wiring."""

from __future__ import annotations

import importlib


def test_all_top_level_hexagon_packages_importable() -> None:
    packages = [
        "swarmh",
        "swarmh.core.domain",
        "swarmh.core.kernel",
        "swarmh.core.planes.execution",
        "swarmh.core.planes.control",
        "swarmh.core.planes.evaluation",
        "swarmh.core.learning",
        "swarmh.core.api",
        "swarmh.core.daemon",
        "swarmh.plugins",
        "swarmh.adapters",
        "swarmh.clients",
    ]
    for pkg in packages:
        assert importlib.import_module(pkg) is not None
