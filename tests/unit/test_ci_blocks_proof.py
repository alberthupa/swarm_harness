"""Temporary failing test to prove CI blocks on test failure (M0-T7 DoD)."""

from __future__ import annotations


def test_ci_blocks_on_failure() -> None:
    expected = 1
    actual = 2
    assert expected == actual
