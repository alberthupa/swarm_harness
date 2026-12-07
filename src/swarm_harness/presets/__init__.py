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


__all__ = ["available_presets", "load_preset"]
