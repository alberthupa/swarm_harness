"""Cockpit TUI client: a stateless view over the control API and event stream (M8-T3)."""

from swarmh.clients.command_line import PaletteCommand, PaletteError, complete, parse_palette
from swarmh.clients.tui.app import Cockpit, run_cockpit
from swarmh.clients.tui.render import render
from swarmh.clients.tui.view_model import CockpitViewModel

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
