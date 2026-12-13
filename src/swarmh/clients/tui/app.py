"""Cockpit controller and curses loop (M8-T3, arch §14).

`Cockpit` is a client of swarmhd and nothing else: it subscribes to one run, keeps a
`CockpitViewModel`, sends every change as a primitive through `SwarmClient.submit`, and rebuilds
itself from a snapshot after a reconnect. A key hands the terminal to `hc attach <session>`
for raw interaction with the selected agent and takes it back afterwards; the run keeps going
in swarmhd meanwhile and the view catches up from the stream.
"""

from __future__ import annotations

import argparse
import io
import shlex
from collections.abc import Callable, Sequence
from typing import Any

from swarmh.clients.cli.main import CliError, add_start_arguments, start_run
from swarmh.clients.command_line import PaletteError, parse_palette
from swarmh.clients.launcher import run_attached
from swarmh.clients.tui.render import render
from swarmh.clients.tui.view_model import CockpitViewModel
from swarmh.sdk import RpcError, Subscription, SwarmClient
from swarmh.sdk.surface import RegistrySurface, load_surface

FEED_BACKFILL = 50
AttachRunner = Callable[[Sequence[str]], int]


class Cockpit:
    """Stateless cockpit controller (all authority stays in swarmhd)."""

    def __init__(
        self,
        client: SwarmClient,
        run_id: str,
        *,
        surface: RegistrySurface | None = None,
        reconnect: Callable[[], SwarmClient] | None = None,
        attach_runner: AttachRunner | None = None,
        hc_binary: str = "hc",
    ) -> None:
        self.client = client
        self.run_id = run_id
        self.surface = surface if surface is not None else load_surface()
        self.vm = CockpitViewModel(run_id=run_id)
        self._reconnect = reconnect
        self._attach_runner = attach_runner or run_attached
        self._hc_binary = hc_binary
        self._sub: Subscription | None = None

    @property
    def subscription(self) -> Subscription | None:
        return self._sub

    # -- stream -------------------------------------------------------------------------------

    def start(self) -> None:
        """Fresh attach: snapshot + recent history, then live events."""
        sub = self.client.subscribe(self.run_id)
        self._sub = sub
        self.vm.load_snapshot(sub.snapshot or {}, int(sub.snapshot_seq or 0), attach=True)
        floor = max(0, self.vm.last_seq - FEED_BACKFILL)
        backfill = self.client.read_events(self.run_id, after_seq=floor, limit=FEED_BACKFILL)
        cursor = self.vm.last_seq
        self.vm.last_seq = floor
        for event in backfill:
            if int(event["seq"]) <= cursor:
                self.vm.apply(event)
        self.vm.last_seq = max(self.vm.last_seq, cursor)
        self.vm.stale = False
        self.vm.connected = True

    def poll(self) -> int:
        """Apply every event received since the last frame; refresh panels at most once."""
        if self._sub is None:
            self.start()
        if self.client.closed is not None:
            self._recover()
            return 0
        assert self._sub is not None
        events = self._sub.drain()
        for event in events:
            self.vm.apply(event)
        if self.vm.stale and self.vm.scrub_seq is None:
            try:
                self.refresh()
            except RpcError:
                self._recover()
        return len(events)

    def refresh(self) -> None:
        snap = self.client.snapshot(self.run_id)
        self.vm.load_snapshot(snap["projections"], int(snap["snapshot_seq"]))

    def _recover(self) -> None:
        """Reconnect and resume after `last_seq`: missed events replay, panels re-snapshot."""
        self.vm.connected = False
        if self._reconnect is None:
            self.vm.message = f"disconnected: {self.client.closed}"
            return
        try:
            self.client = self._reconnect()
            self._sub = self.client.subscribe(self.run_id, after_seq=self.vm.last_seq)
            self.refresh()
        except (OSError, RpcError) as exc:
            self.vm.message = f"reconnecting... ({exc})"
            return
        self.vm.connected = True
        self.vm.message = "reconnected"

    # -- actions (every one is a primitive through the bus) -----------------------------------

    def execute(self, line: str) -> dict[str, Any] | None:
        if line.split(maxsplit=1)[:1] == ["start"]:
            self.start_draft(line)
            return None
        pending = [cid for cid, _ in self.vm.pending_approvals()]
        try:
            command = parse_palette(line, self.surface, pending=pending)
        except PaletteError as exc:
            self.vm.message = f"palette: {exc}"
            return None
        try:
            reply = self.client.submit(
                self.run_id, command.primitive, command.params, mode=command.mode
            )
        except RpcError as exc:
            self.vm.message = f"{command.primitive}: {exc.message}"
            return None
        status = reply["status"]
        detail = reply.get("error_code") or reply.get("reason") or ""
        self.vm.message = f"{command.primitive}: {status} {detail}".rstrip()
        return reply

    def start_draft(self, line: str) -> None:
        if self.vm.scrub_seq is not None or self.vm.run_state.get("status") != "draft":
            self.vm.message = "Open a live draft to start agents."
            return
        parser = argparse.ArgumentParser(prog="start", add_help=False, exit_on_error=False)
        add_start_arguments(parser)
        parser.set_defaults(json=False)
        try:
            args, extra = parser.parse_known_args([self.run_id, *shlex.split(line)[1:]])
            if extra:
                raise CliError(f"unknown start arguments: {' '.join(extra)}")
            output = io.StringIO()
            start_run(self.client, args, output)
            self.vm.message = output.getvalue().splitlines()[0]
        except (ValueError, argparse.ArgumentError, CliError, RpcError) as exc:
            self.vm.message = f"start: {exc}"

    # -- replay scrubber (M9-T5): read-only, the run keeps going live --------------------------

    def scrub_to(self, at_seq: int) -> None:
        target = max(0, min(at_seq, self.vm.last_seq))
        try:
            frame = self.client.replay(self.run_id, at_seq=target)
        except RpcError as exc:
            self.vm.message = f"replay: {exc.message}"
            return
        self.vm.load_frame(frame)
        event = self.vm.scrub_event
        changed = ",".join(frame.get("changed", ())) or "-"
        actor = (event or {}).get("actor") or {}
        what = f"{event['type']} by {actor.get('kind')}:{actor.get('id')}" if event else ""
        self.vm.message = f"replay @{target}: {what}  changed={changed}  (l: live)"

    def scrub_step(self, delta: int) -> None:
        start = self.vm.scrub_seq if self.vm.scrub_seq is not None else self.vm.last_seq
        self.scrub_to(start + delta)

    def scrub_landmark(self, direction: int) -> None:
        """Jump to the previous (-1) or next (+1) landmark event (structure, verdicts, forks)."""
        start = self.vm.scrub_seq if self.vm.scrub_seq is not None else self.vm.last_seq
        try:
            seqs = [int(m["seq"]) for m in self.client.timeline(self.run_id)]
        except RpcError as exc:
            self.vm.message = f"replay: {exc.message}"
            return
        targets = [s for s in seqs if (s < start if direction < 0 else s > start)]
        if not targets:
            self.vm.message = "no earlier landmark" if direction < 0 else "no later landmark"
            return
        self.scrub_to(targets[-1] if direction < 0 else targets[0])

    def go_live(self) -> None:
        self.vm.leave_scrub()
        self.vm.message = "live"
        try:
            self.refresh()
        except RpcError:
            self._recover()

    def select_next_agent(self) -> None:
        self.vm.selected_agent += 1

    def jump_in(self) -> int | None:
        """Hand the terminal to `hc attach` for the selected agent (caller suspends curses)."""
        agent = self.vm.selected()
        if agent is None or not agent.get("session_id"):
            self.vm.message = "no live session for the selected agent"
            return None
        code = self._attach_runner([self._hc_binary, "attach", str(agent["session_id"])])
        self.vm.message = f"detached from {agent.get('agent_id')} (exit {code})"
        return code

    def frame(self, width: int, height: int, *, prompt: str | None = None) -> list[str]:
        return render(self.vm, width, height, prompt=prompt)


def run_cockpit(
    client: SwarmClient,
    run_id: str,
    *,
    reconnect: Callable[[], SwarmClient] | None = None,
) -> int:
    """`swarmh tui RUN`: build the cockpit (with its reconnect factory) and run the curses loop."""
    cockpit = Cockpit(client, run_id, reconnect=reconnect)
    cockpit.start()
    return _curses_loop(cockpit)


def _curses_loop(cockpit: Cockpit) -> int:  # pragma: no cover - needs a tty
    import curses

    def _loop(screen: Any) -> int:
        curses.curs_set(0)
        screen.timeout(100)
        prompt: str | None = None
        while True:
            cockpit.poll()
            height, width = screen.getmaxyx()
            for row, text in enumerate(cockpit.frame(width - 1, height, prompt=prompt)):
                screen.addstr(row, 0, text)
            screen.refresh()
            key = screen.getch()
            if key == -1:
                continue
            if prompt is not None:
                if key in (10, 13):
                    cockpit.execute(prompt[1:])
                    prompt = None
                elif key == 27:
                    prompt = None
                elif key in (curses.KEY_BACKSPACE, 127, 8):
                    prompt = prompt[:-1] if len(prompt) > 1 else ":"
                elif 32 <= key < 127:
                    prompt += chr(key)
                continue
            if key == ord("q"):
                return 0
            if key == ord(":"):
                prompt = ":"
            elif key == ord("a"):
                cockpit.execute("approve")
            elif key == ord("d"):
                cockpit.execute("deny denied from cockpit")
            elif key == 9:
                cockpit.select_next_agent()
            elif key == ord("r"):
                cockpit.refresh()
            elif key == ord("["):
                cockpit.scrub_step(-1)
            elif key == ord("]"):
                cockpit.scrub_step(1)
            elif key == ord("{"):
                cockpit.scrub_landmark(-1)
            elif key == ord("}"):
                cockpit.scrub_landmark(1)
            elif key == ord("l"):
                cockpit.go_live()
            elif key == ord("j"):
                curses.def_prog_mode()
                curses.endwin()
                try:
                    cockpit.jump_in()
                finally:
                    curses.reset_prog_mode()
                    screen.refresh()

    return int(curses.wrapper(_loop))


__all__ = ["AttachRunner", "Cockpit", "run_cockpit"]
