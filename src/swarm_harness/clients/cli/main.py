"""`swarm` — the registry-driven command-line client (M8-T2, arch §14).

Every primitive in the registry is a subcommand named exactly like it (`swarm
topology.reconfigure --run R --graph mesh`), with one flag per registry param; the parser is
built at runtime from the SDK's generated registry surface, so no command list is hard-coded.
A handful of conveniences sit on top (`new`, `runs`, `events`, `snapshot`, `approvals`, `help`,
`tui`, `operator`, `daemon`). The CLI is a pure client: it connects to swarmd's socket, proves
its actor with a token file, and submits envelopes; the daemon validates, authorizes and logs.

Exit codes: 0 accepted / ok, 1 rejected, 2 usage or connection error, 3 pending approval.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import socket
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TextIO

from swarm_harness.clients.launcher import run_swarmd_foreground, spawn_swarmd
from swarm_harness.sdk import RpcError, SwarmClient
from swarm_harness.sdk.client import ConnectionClosedError
from swarm_harness.sdk.surface import (
    ParamSurface,
    PrimitiveSurface,
    RegistrySurface,
    coerce_param,
    load_surface,
    overview_help,
    primitive_help,
)

EXIT_OK = 0
EXIT_REJECTED = 1
EXIT_ERROR = 2
EXIT_PENDING = 3
_STOP_WAIT_SECONDS = 10.0

CONVENIENCE_COMMANDS = (
    "new",
    "runs",
    "snapshot",
    "events",
    "approvals",
    "help",
    "tui",
    "operator",
    "daemon",
)


class CliError(Exception):
    """Usage or value error reported to the user without a traceback."""


# -- values ------------------------------------------------------------------------------------


def coerce_value(param: ParamSurface, raw: str) -> Any:
    """Turn a command-line string into the registry param type."""
    try:
        return coerce_param(param, raw)
    except ValueError as exc:
        raise CliError(str(exc)) from exc


# -- parser ------------------------------------------------------------------------------------


def _add_primitive_parser(subparsers: Any, prim: PrimitiveSurface) -> None:
    parser = subparsers.add_parser(
        prim.name,
        help=prim.description,
        description=primitive_help(prim),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.set_defaults(primitive=prim.name)
    parser.add_argument("--run", required=True, help="target run id")
    for p in prim.params:
        flags = [f"--{p.name}"]
        if "_" in p.name:
            flags.append(f"--{p.name.replace('_', '-')}")
        parser.add_argument(
            *flags,
            dest=f"p_{p.name}",
            required=p.required,
            metavar=p.type.upper(),
            help=p.description or None,
        )
    parser.add_argument("--mode", choices=("command", "proposal"), default="command")
    parser.add_argument("--justification")
    parser.add_argument("--expected-revision", help='JSON object, e.g. {"config": 3}')
    parser.add_argument("--idempotency-key")
    parser.add_argument("--cause", help="event id this command responds to")


def build_parser(surface: RegistrySurface | None = None) -> argparse.ArgumentParser:
    surface = surface if surface is not None else load_surface()
    parser = argparse.ArgumentParser(
        prog="swarm",
        description="Swarm Harness client. `swarm help` lists every primitive.",
    )
    parser.add_argument(
        "--state-dir",
        default=os.environ.get("SWARM_STATE_DIR", ".swarm"),
        help="swarmd state directory (socket + tokens); env SWARM_STATE_DIR",
    )
    parser.add_argument("--token", default="user.token", help="token file name in <state>/tokens")
    parser.add_argument("--json", action="store_true", help="print raw JSON replies")
    parser.add_argument(
        "--no-autostart", action="store_true", help="fail instead of starting swarmd"
    )
    parser.add_argument("--session", default=os.environ.get("SWARM_SESSION", "hc"))
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    new = sub.add_parser("new", help="create a run from an aim (run.create)")
    new.add_argument("aim")
    new.add_argument("--run-id")
    new.add_argument("--approval-mode", choices=("autonomous", "supervised", "manual"))
    sub.add_parser("runs", help="list runs")
    snap = sub.add_parser("snapshot", help="print a run's projections")
    snap.add_argument("run")
    events = sub.add_parser("events", help="print a run's events")
    events.add_argument("run")
    events.add_argument("--after", type=int, default=0)
    events.add_argument("--follow", action="store_true", help="keep streaming live events")
    approvals = sub.add_parser("approvals", help="list pending approvals of a run")
    approvals.add_argument("run")
    help_cmd = sub.add_parser("help", help="describe primitives")
    help_cmd.add_argument("primitive", nargs="?")
    tui = sub.add_parser("tui", help="open the cockpit for a run")
    tui.add_argument("run")
    op = sub.add_parser("operator", help="translate a request into primitives (preview first)")
    op.add_argument("run")
    op.add_argument("text")
    op.add_argument("--yes", action="store_true", help="execute without asking")
    daemon = sub.add_parser("daemon", help="start or inspect swarmd")
    daemon.add_argument("action", choices=("start", "status", "stop"))
    daemon.add_argument("--foreground", action="store_true")

    for prim in sorted(surface.primitives, key=lambda p: p.name):
        _add_primitive_parser(sub, prim)
    return parser


def envelope_from_args(args: argparse.Namespace, surface: RegistrySurface) -> dict[str, Any]:
    prim = surface.get(str(args.primitive))
    if prim is None:  # pragma: no cover - argparse only offers known primitives
        raise CliError(f"unknown primitive {args.primitive}")
    params: dict[str, Any] = {}
    for p in prim.params:
        raw = getattr(args, f"p_{p.name}", None)
        if raw is not None:
            params[p.name] = coerce_value(p, raw)
    env: dict[str, Any] = {"run_id": args.run, "primitive": prim.name, "params": params}
    env["mode"] = args.mode
    for key in ("justification", "idempotency_key", "cause"):
        if getattr(args, key, None) is not None:
            env[key] = getattr(args, key)
    if args.expected_revision is not None:
        try:
            env["expected_revision"] = json.loads(args.expected_revision)
        except json.JSONDecodeError as exc:
            raise CliError("--expected-revision must be a JSON object") from exc
    return env


# -- connection --------------------------------------------------------------------------------


def _paths(state_dir: str) -> tuple[Path, Path]:
    root = Path(state_dir).resolve()
    return root / "swarmd.sock", root / "tokens"


def _socket_alive(path: Path) -> bool:
    if not path.exists():
        return False
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.connect(str(path))
    except OSError:
        return False
    finally:
        probe.close()
    return True


def start_daemon(state_dir: str, session: str, *, foreground: bool = False) -> int:
    """Start swarmd as its own process (the CLI never embeds the core: arch §15)."""
    if foreground:
        return run_swarmd_foreground(state_dir, session)
    sock, _ = _paths(state_dir)
    spawn_swarmd(state_dir, session)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if _socket_alive(sock):
            return EXIT_OK
        time.sleep(0.1)
    raise CliError(f"swarmd did not come up on {sock}")


def connect(args: argparse.Namespace) -> SwarmClient:
    sock, tokens = _paths(args.state_dir)
    if not _socket_alive(sock):
        if args.no_autostart:
            raise CliError(f"swarmd is not running on {sock} (try `swarm daemon start`)")
        start_daemon(args.state_dir, args.session)
    token_path = tokens / args.token
    try:
        token = token_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise CliError(f"cannot read token {token_path}: {exc}") from exc
    return SwarmClient.connect_unix(str(sock), token=token)


def reconnect_factory(args: argparse.Namespace) -> Callable[[], SwarmClient]:
    """How a long-lived client (the cockpit) re-establishes its link after a drop.

    It never auto-starts swarmd: a daemon that went away was stopped or crashed, and the
    cockpit keeps showing `RECONNECTING` until it is back.
    """

    def _reconnect() -> SwarmClient:
        again = argparse.Namespace(**{**vars(args), "no_autostart": True})
        try:
            return connect(again)
        except CliError as exc:
            raise ConnectionError(str(exc)) from exc

    return _reconnect


# -- output ------------------------------------------------------------------------------------


def format_reply(reply: dict[str, Any]) -> tuple[str, int]:
    status = reply["status"]
    events = ", ".join(f"{e['type']}#{e['seq']}" for e in reply.get("events", ()))
    if status == "accepted":
        text = f"accepted {reply['command_id']}" + (f"  [{events}]" if events else "")
        if reply.get("result"):
            text += "\n" + json.dumps(reply["result"], indent=2, sort_keys=True)
        return text, EXIT_OK
    if status == "pending_approval":
        return (
            f"pending approval {reply['command_id']}: {reply.get('reason')}\n"
            f"  approve: swarm approval.grant --run {reply['run_id']} "
            f"--command-id {reply['command_id']}\n"
            f"  deny:    swarm approval.deny --run {reply['run_id']} "
            f"--command-id {reply['command_id']} --reason ...",
            EXIT_PENDING,
        )
    return f"rejected [{reply.get('error_code')}] {reply.get('reason')}", EXIT_REJECTED


def format_event(event: dict[str, Any]) -> str:
    actor = event.get("actor", {})
    payload = json.dumps(event.get("payload", {}), sort_keys=True)
    if len(payload) > 120:
        payload = payload[:117] + "..."
    return f"{event['seq']:>5} {event['type']:<28} {actor.get('kind')}:{actor.get('id')}  {payload}"


# -- commands ----------------------------------------------------------------------------------


def _emit(out: TextIO, args: argparse.Namespace, data: Any, text: str) -> None:
    out.write((json.dumps(data, indent=2, sort_keys=True) if args.json else text) + "\n")


def run_command(args: argparse.Namespace, out: TextIO, surface: RegistrySurface) -> int:
    cmd = args.command
    if cmd == "help":
        if args.primitive:
            prim = surface.get(args.primitive)
            if prim is None:
                raise CliError(f"unknown primitive '{args.primitive}'")
            out.write(primitive_help(prim) + "\n")
        else:
            out.write(overview_help(surface) + "\n")
        return EXIT_OK
    if cmd == "daemon":
        return _daemon(args, out)
    if cmd == "tui":
        from swarm_harness.clients.tui import run_cockpit

        with connect(args) as client:
            return int(run_cockpit(client, args.run, reconnect=reconnect_factory(args)))
    if cmd == "operator":
        from swarm_harness.clients.operator import run_operator_cli

        if args.token == "user.token":
            args.token = "operator.token"  # the operator acts as the operator actor (§8.4)
        with connect(args) as client:
            return run_operator_cli(client, args.run, args.text, out=out, assume_yes=args.yes)

    with connect(args) as client:
        if cmd == "new":
            run_id = args.run_id or f"run_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:4]}"
            params: dict[str, Any] = {"aim": args.aim}
            if args.approval_mode:
                params["approval_mode"] = args.approval_mode
            reply = client.submit(run_id, "run.create", params)
            text, code = format_reply(reply)
            _emit(out, args, reply, f"{run_id}\n{text}")
            return code
        if cmd == "runs":
            runs = client.runs()
            lines = [
                f"{r['run_id']:<32} {r['status']:<18} {r['approval_mode']:<10} "
                f"seq={r['last_seq']:<5} pending={r['pending_approvals']}  {r['aim']}"
                for r in runs
            ]
            _emit(out, args, runs, "\n".join(lines) if lines else "(no runs)")
            return EXIT_OK
        if cmd == "snapshot":
            snap = client.snapshot(args.run)
            out.write(json.dumps(snap, indent=2, sort_keys=True) + "\n")
            return EXIT_OK
        if cmd == "approvals":
            pending = client.snapshot(args.run)["projections"]["run_state"]["pending_approvals"]
            lines = [
                f"{cid}  {p.get('primitive')} by {p.get('actor', {}).get('kind')}:"
                f"{p.get('actor', {}).get('id')}  {json.dumps(p.get('params', {}))}"
                for cid, p in sorted(pending.items())
            ]
            _emit(out, args, pending, "\n".join(lines) if lines else "(no pending approvals)")
            return EXIT_OK
        if cmd == "events":
            return _events(client, args, out)
        reply = client.submit_envelope(client.envelope(**_envelope_kwargs(args, surface)))
        text, code = format_reply(reply)
        _emit(out, args, reply, text)
        return code


def _envelope_kwargs(args: argparse.Namespace, surface: RegistrySurface) -> dict[str, Any]:
    env = envelope_from_args(args, surface)
    kwargs: dict[str, Any] = {
        "run_id": env["run_id"],
        "primitive": env["primitive"],
        "params": env["params"],
        "mode": env["mode"],
    }
    for key in ("justification", "idempotency_key", "cause", "expected_revision"):
        if key in env:
            kwargs[key] = env[key]
    return kwargs


def _events(client: SwarmClient, args: argparse.Namespace, out: TextIO) -> int:
    if not args.follow:
        after = args.after
        while True:
            page = client.read_events(args.run, after_seq=after)
            if not page:
                return EXIT_OK
            for event in page:
                out.write((json.dumps(event) if args.json else format_event(event)) + "\n")
            after = page[-1]["seq"]
    sub = client.subscribe(args.run, after_seq=args.after)
    try:
        while True:
            event = sub.events.get()
            out.write((json.dumps(event) if args.json else format_event(event)) + "\n")
            out.flush()
    except KeyboardInterrupt:
        return EXIT_OK


def _daemon(args: argparse.Namespace, out: TextIO) -> int:
    sock, _ = _paths(args.state_dir)
    alive = _socket_alive(sock)
    if args.action == "status":
        out.write(f"swarmd {'running' if alive else 'not running'} ({sock})\n")
        return EXIT_OK if alive else EXIT_REJECTED
    if args.action == "stop":
        if not alive:
            out.write("swarmd not running\n")
            return EXIT_OK
        # If the daemon goes away mid-reply, the wait below decides the outcome.
        with connect(args) as client, contextlib.suppress(ConnectionClosedError):
            client.call("daemon.shutdown")
        deadline = time.monotonic() + _STOP_WAIT_SECONDS
        while _socket_alive(sock):
            if time.monotonic() >= deadline:
                raise CliError(f"swarmd accepted shutdown but is still serving on {sock}")
            time.sleep(0.05)
        out.write("swarmd stopped\n")
        return EXIT_OK
    if alive:
        out.write(f"swarmd already running ({sock})\n")
        return EXIT_OK
    code = start_daemon(args.state_dir, args.session, foreground=args.foreground)
    if not args.foreground:
        out.write(f"swarmd started ({sock})\n")
    return code


def main(argv: Sequence[str] | None = None, *, out: TextIO | None = None) -> int:
    out = out if out is not None else sys.stdout
    surface = load_surface()
    parser = build_parser(surface)
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help(out)
        return EXIT_ERROR
    try:
        return run_command(args, out, surface)
    except CliError as exc:
        sys.stderr.write(f"swarm: {exc}\n")
        return EXIT_ERROR
    except RpcError as exc:
        sys.stderr.write(f"swarm: {exc.message}" + (f" ({exc.data})" if exc.data else "") + "\n")
        return EXIT_ERROR


__all__ = [
    "CONVENIENCE_COMMANDS",
    "EXIT_ERROR",
    "EXIT_OK",
    "EXIT_PENDING",
    "EXIT_REJECTED",
    "CliError",
    "build_parser",
    "coerce_value",
    "envelope_from_args",
    "format_event",
    "format_reply",
    "main",
]
