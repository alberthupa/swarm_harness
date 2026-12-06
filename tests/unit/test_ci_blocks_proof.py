"""Temporary failing test to prove CI blocks on test failure (M0-T7 DoD)."""

from __future__ import annotations


def test_ci_blocks_on_failure() -> None:
    assert False, "Intentional M0-T7 CI block verification"
