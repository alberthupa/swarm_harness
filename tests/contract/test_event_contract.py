"""Event-contract compatibility check placeholder (expanded in M0-T3 and M1-T5)."""

from __future__ import annotations

import pytest

import swarm_harness.core.domain as domain


@pytest.mark.schema
def test_domain_module_importable_for_event_contract() -> None:
    assert domain is not None
