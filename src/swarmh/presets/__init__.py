"""Committed run-config presets (pure data, stdlib-only loader) (M6-T1, arch §17.3).

A preset is the full description of a run: aim, objective, and a `config.propose` payload. It
carries no code; the core materializes it strictly through primitives on the command bus.
"""

from __future__ import annotations

import copy
import json
from importlib import resources
from typing import Any

_PRESET_NAMES: tuple[str, ...] = ("swarm_debate",)
# `swarmh bench` suites (M10-T4): pure data, parsed by `core.learning.BenchSuite`.
_BENCH_SUITES: tuple[str, ...] = ("bench_policy_ab", "bench_rsi_vs_cold")


def available_presets() -> tuple[str, ...]:
    """Names of the presets shipped with the package."""
    return _PRESET_NAMES


def load_preset(name: str, *, workspace: str | None = None) -> dict[str, Any]:
    """Load preset `name`; when `workspace` is given, set it as every agent's `options.cwd`."""
    if name not in _PRESET_NAMES:
        msg = f"Unknown preset '{name}' (available: {list(_PRESET_NAMES)})"
        raise KeyError(msg)
    raw = resources.files(__name__).joinpath(f"{name}.json").read_text(encoding="utf-8")
    preset: dict[str, Any] = json.loads(raw)
    if workspace is not None:
        for agent in preset["config"]["agents"]:
            options = dict(agent.get("options", {}))
            options["cwd"] = workspace
            agent["options"] = options
    return copy.deepcopy(preset)


def available_bench_suites() -> tuple[str, ...]:
    """Names of the bench suites shipped with the package."""
    return _BENCH_SUITES


def load_bench_suite(name: str) -> dict[str, Any]:
    """Raw JSON of a shipped bench suite (e.g. `bench_rsi_vs_cold`)."""
    if name not in _BENCH_SUITES:
        msg = f"Unknown bench suite '{name}' (available: {list(_BENCH_SUITES)})"
        raise KeyError(msg)
    raw = resources.files(__name__).joinpath(f"{name}.json").read_text(encoding="utf-8")
    suite: dict[str, Any] = json.loads(raw)
    return suite


__all__ = ["available_bench_suites", "available_presets", "load_bench_suite", "load_preset"]
