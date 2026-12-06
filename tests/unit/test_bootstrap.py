"""Bootstrap unit tests verifying top-level package imports."""

from __future__ import annotations

import swarm_harness


def test_package_imports_cleanly() -> None:
    assert isinstance(swarm_harness.__version__, str)
    assert swarm_harness.__version__ != ""
