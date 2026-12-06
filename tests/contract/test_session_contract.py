"""Shared SessionPort adapter contract tests (M3-T1 skeleton, populated in M3-T2 & M3-T3)."""

from __future__ import annotations

import pytest

from tests.contract.session_conformance import (
    assert_capability_descriptor_populated,
    assert_interrupt_stop_and_unknown_errors,
    assert_protocol_compliance,
    assert_send_and_read_output,
    assert_spawn_labels_durability_and_listing,
    assert_subscribe_ordered_and_scoped_by_run,
    assert_turn_gated_send_and_blocked_refusal,
)


@pytest.mark.contract
def test_session_conformance_kit_exports_all_contract_checks() -> None:
    checks = (
        assert_protocol_compliance,
        assert_spawn_labels_durability_and_listing,
        assert_send_and_read_output,
        assert_interrupt_stop_and_unknown_errors,
        assert_turn_gated_send_and_blocked_refusal,
        assert_subscribe_ordered_and_scoped_by_run,
        assert_capability_descriptor_populated,
    )
    assert all(callable(fn) for fn in checks)
