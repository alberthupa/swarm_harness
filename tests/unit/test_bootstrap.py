"""Bootstrap unit tests verifying top-level package imports."""

from __future__ import annotations

import swarmh


def test_package_imports_cleanly() -> None:
    assert isinstance(swarmh.__version__, str)
    assert swarmh.__version__ != ""
