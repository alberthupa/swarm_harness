"""Registry command-line syntax shared by the cockpit palette and the operator (M8-T3, T4).

    topology.reconfigure graph=mesh        any registry primitive, `param=value` pairs
    propose interaction.switch protocol=x  same, submitted with mode=proposal
    approve [COMMAND_ID]                   approval.grant (default: oldest pending)
    deny [COMMAND_ID] REASON...            approval.deny  (default: oldest pending)
    checkpoint [REASON...]                 evaluation.checkpoint (non-authoritative check)

Values are parsed with the registry param types (`sdk.surface.coerce_param`); completion
comes from the same generated surface as the CLI. Nothing here talks to the daemon.
"""

from __future__ import annotations

import shlex
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from swarmh.sdk.surface import RegistrySurface, coerce_param

SHORTCUTS = ("approve", "deny", "propose", "checkpoint")


@dataclass(frozen=True, slots=True)
class PaletteCommand:
    primitive: str
    params: dict[str, Any] = field(default_factory=dict)
    mode: str = "command"


class PaletteError(ValueError):
    pass


def parse_palette(
    line: str,
    surface: RegistrySurface,
    *,
    pending: Sequence[str] = (),
) -> PaletteCommand:
    try:
        words = shlex.split(line.strip())
    except ValueError as exc:
        raise PaletteError(str(exc)) from exc
    if not words:
        raise PaletteError("empty command")
    head, rest = words[0], words[1:]
    if head in {"approve", "deny"}:
        command_id: str | None = None
        if rest and (rest[0] in pending or rest[0].startswith("cmd_")):
            command_id, rest = rest[0], rest[1:]
        if command_id is None:
            if not pending:
                raise PaletteError("nothing is pending approval")
            command_id = pending[0]
        if head == "approve":
            params: dict[str, Any] = {"command_id": command_id}
            if rest:
                params["note"] = " ".join(rest)
            return PaletteCommand("approval.grant", params)
        if not rest:
            raise PaletteError("deny needs a reason")
        return PaletteCommand("approval.deny", {"command_id": command_id, "reason": " ".join(rest)})
    if head == "checkpoint":
        params = {"reason": " ".join(rest)} if rest else {}
        return PaletteCommand("evaluation.checkpoint", params)
    mode = "command"
    if head == "propose":
        if not rest:
            raise PaletteError("propose what?")
        mode, head, rest = "proposal", rest[0], rest[1:]
    prim = surface.get(head)
    if prim is None:
        raise PaletteError(f"unknown primitive '{head}'")
    params = {}
    for word in rest:
        key, sep, raw = word.partition("=")
        if not sep:
            raise PaletteError(f"expected param=value, got '{word}'")
        param = prim.param(key.replace("-", "_"))
        if param is None:
            raise PaletteError(f"{prim.name} has no param '{key}'")
        try:
            params[param.name] = coerce_param(param, raw)
        except ValueError as exc:
            raise PaletteError(str(exc)) from exc
    missing = [p.name for p in prim.params if p.required and p.name not in params]
    if missing:
        raise PaletteError(f"{prim.name} needs: {', '.join(missing)}")
    return PaletteCommand(prim.name, params, mode)


def complete(prefix: str, surface: RegistrySurface) -> list[str]:
    """Completions for the first word: shortcuts and every public primitive."""
    names = [*SHORTCUTS, *sorted(p.name for p in surface.public())]
    return [n for n in names if n.startswith(prefix)]


__all__ = ["SHORTCUTS", "PaletteCommand", "PaletteError", "complete", "parse_palette"]
