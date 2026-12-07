"""Scriptable fake harness driver for tests and fake-backed runs (M6-T1)."""

from swarm_harness.adapters.harness_fake.driver import (
    FakeHarnessDriver,
    fake_harness_capability_descriptor,
)

__all__ = ["FakeHarnessDriver", "fake_harness_capability_descriptor"]
