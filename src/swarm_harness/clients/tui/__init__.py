"""Cockpit TUI client: a stateless view over the control API and event stream (M8-T3)."""

from swarm_harness.clients.command_line import PaletteCommand, PaletteError, complete, parse_palette
from swarm_harness.clients.tui.app import Cockpit, run_cockpit
from swarm_harness.clients.tui.render import render
from swarm_harness.clients.tui.view_model import CockpitViewModel

__all__ = [
    "Cockpit",
    "CockpitViewModel",
    "PaletteCommand",
    "PaletteError",
    "complete",
    "parse_palette",
    "render",
    "run_cockpit",
]
