"""`swarmh` — the registry-driven command-line client (M8-T2, arch §14).

Every primitive in the registry is a subcommand named exactly like it (`swarm
topology.reconfigure --run R --graph mesh`), with one flag per registry param; the parser is
built at runtime from the SDK's generated registry surface, so no command list is hard-coded.
A handful of conveniences sit on top (`new`, `runs`, `events`, `snapshot`, `approvals`, `help`,
`tui`, `web`, `operator`, `daemon`). The CLI is a pure client: it connects to swarmhd's socket,
proves its actor with a token file, and submits envelopes; the daemon validates, authorizes and
logs.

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
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import urlencode

from swarmh.clients.cli.config import (
    DEFAULT_AGENT_COUNT,
    DEFAULT_HARNESS,
    DEFAULT_OPENCODE_MODEL,
    RunConfigError,
    config_propose_params,
    load_config_file,
    resolve_start_config,
)
from swarmh.clients.launcher import (
    open_browser,
    run_attached,
    run_bench,
    run_rsi,
    run_swarmd_foreground,
    spawn_swarmd,
)
from swarmh.sdk import RpcError, SwarmClient, resolve_learning_home
from swarmh.sdk.client import ConnectionClosedError
from swarmh.sdk.paths import resolve_daemons_dir
from swarmh.sdk.surface import (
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
#: Default idle auto-shutdown timeout (seconds) for CLI-autostarted daemons (Option A).
DEFAULT_AUTOSTART_IDLE_TIMEOUT_SECONDS = 1800.0
#: Read-only commands that must not create a brand-new `.swarmh` dir / daemon in empty dirs.
_READ_ONLY_NO_CREATE_COMMANDS: frozenset[str] = frozenset(
    {"runs", "snapshot", "events", "approvals", "replay"}
)
_ACTIVE_RUN_STATUSES: frozenset[str] = frozenset(
    {"running", "evaluating", "deciding", "awaiting_approval"}
)
#: Where swarmhd publishes its loopback web endpoint (written by the web adapter, ADR 0021).
WEB_INFO_NAME = "web.json"

CONVENIENCE_COMMANDS = (
    "new",
    "start",
    "pause",
    "resume",
    "ledger",
    "bench",
    "runs",
    "snapshot",
    "events",
    "approvals",
    "help",
    "tui",
    "web",
    "operator",
    "daemon",
    "doctor",
    "pack",
    "replay",
    "fork",
    "telemetry",
    "front",
    "rsi",
)


# `swarmh ledger <action>` -> (ledger table, columns shown in the text view).
LEDGER_TABLE_ACTIONS: dict[str, tuple[str, tuple[str, ...]]] = {
    "runs": (
        "runs",
        (
            "run_id",
            "task_category",
            "outcome",
            "final_best_score",
            "constraints_ok",
            "total_cost_usd",
            "trajectory_signature",
        ),
    ),
    "pairings": (
        "agent_pairings",
        (
            "run_id",
            "agent_name",
            "harness_id",
            "model_id",
            "tokens_used",
            "cost_usd",
            "candidates_submitted",
            "contributed_to_winner",
        ),
    ),
    "phases": (
        "phase_trajectories",
        (
            "run_id",
            "phase_index",
            "context_condition",
            "topology",
            "interaction_protocol",
            "decision_protocol",
            "score_before",
            "score_after",
            "score_delta",
            "cost_delta_usd",
        ),
    ),
    "evaluations": (
        "evaluations",
        ("eval_id", "run_id", "at_seq", "phase_index", "evaluator_id", "best_score"),
    ),
    "priors": (
        "rsi_priors",
        (
            "prior_id",
            "task_category",
            "context_condition",
            "recommended_transition",
            "supporting_runs",
            "mean_score_delta",
            "confidence_interval",
            "score_per_usd",
            "promoted",
        ),
    ),
    "lessons": (
        "rsi_lessons",
        ("lesson_id", "task_category", "scope", "times_retrieved", "empirical_lift", "promoted"),
    ),
    "competence": (
        "competence",
        (
            "task_category",
            "harness_id",
            "model_id",
            "effort_tier",
            "runs",
            "wins",
            "win_rate",
            "mean_score",
            "total_cost_usd",
        ),
    ),
    "adoptions": ("rsi_adoptions", ("run_id", "kind", "ref_id", "adopted_as", "explored")),
    "promotions": (
        "rsi_promotions",
        ("bench_id", "kind", "ref_id", "metric", "baseline", "treatment", "delta"),
    ),
}
LEDGER_OTHER_ACTIONS: tuple[str, ...] = ("status", "export", "rebuild", "distill", "advise")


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


def add_start_arguments(start: argparse.ArgumentParser) -> None:
    start.add_argument("run", help="target run id")
    start.add_argument(
        "-c",
        "--config",
        dest="config_file",
        metavar="PATH",
        help="JSON or YAML run config file (count, harness, model, agents, topology, ...)",
    )
    start.add_argument(
        "-n",
        "--count",
        type=int,
        help=f"number of agents to launch (default: {DEFAULT_AGENT_COUNT})",
    )
    start.add_argument(
        "--harness",
        help=f"default harness when using --count (default: {DEFAULT_HARNESS})",
    )
    start.add_argument(
        "--model",
        help=f"default model when using --count (default for opencode: {DEFAULT_OPENCODE_MODEL})",
    )
    start.add_argument("--effort", help="default effort tier when using --count")
    start.add_argument(
        "--agent",
        action="append",
        dest="agents",
        default=[],
        metavar="SPEC",
        help=(
            "explicit agent spec: HARNESS, ID:HARNESS, ID:HARNESS:MODEL, or "
            "ID:HARNESS:MODEL:EFFORT (repeatable; overrides default roster)"
        ),
    )
    start.add_argument(
        "--agents-json",
        metavar="JSON",
        help='inline JSON array of agent specs, e.g. \'[{"harness":"opencode","model":"..."}]\'',
    )
    start.add_argument("--topology", help="topology graph (default: mesh)")
    start.add_argument(
        "--interaction",
        help="interaction protocol (default: independent_exploration)",
    )
    start.add_argument(
        "--decision",
        help="decision protocol (default: majority without evaluators, best_of_n with evaluators)",
    )
    start.add_argument(
        "--control-policy",
        help="control policy plugin (default: rule_table; pass 'none' for manual control)",
    )
    start.add_argument(
        "--lead",
        metavar="AGENT_ID",
        help="orchestrator / root / hub / delegator agent_id (default: first agent in config)",
    )
    permissions = start.add_mutually_exclusive_group()
    permissions.add_argument(
        "--permission-profile",
        choices=("default", "read_only", "workspace_write", "auto_workspace", "full_access"),
        help="harness permission profile (default: auto_workspace)",
    )
    permissions.add_argument(
        "--bypass-permissions",
        action="store_true",
        default=None,
        help="launch every agent with full access, overriding per-agent permission profiles",
    )
    start.add_argument("--objective", help="override objective statement (default: the run's aim)")
    start.add_argument(
        "--intake",
        choices=("fast", "agent", "off"),
        default="fast",
        help="RSI intake mode: fast (auto-apply promoted defaults), agent (Front Agent), or off",
    )
    start.add_argument(
        "--propose-only",
        action="store_true",
        help="propose objective and config without approving/spawning yet",
    )


def build_parser(surface: RegistrySurface | None = None) -> argparse.ArgumentParser:
    surface = surface if surface is not None else load_surface()
    parser = argparse.ArgumentParser(
        prog="swarmh",
        description="Swarm Harness client. `swarmh help` lists every primitive.",
    )
    parser.add_argument(
        "--state-dir",
        default=os.environ.get("SWARMH_STATE_DIR", ".swarmh"),
        help="swarmhd state directory (socket + tokens); env SWARMH_STATE_DIR",
    )
    parser.add_argument(
        "--learning-home",
        default=None,
        help="global learning home directory (ledger, genomes, bundles); env SWARMH_LEARNING_HOME",
    )
    parser.add_argument(
        "--token",
        default=(
            os.environ.get("SWARMH_TOKEN") or os.environ.get("SWARMH_AUTH_FILE") or "user.token"
        ),
        help="token file name in <state>/tokens; env SWARMH_TOKEN or SWARMH_AUTH_FILE",
    )
    parser.add_argument("--json", action="store_true", help="print raw JSON replies")
    parser.add_argument(
        "--no-autostart",
        action="store_true",
        default=_env_flag(os.environ.get("SWARMH_NO_AUTOSTART")),
        help="fail instead of starting swarmhd (also env SWARMH_NO_AUTOSTART=1)",
    )
    parser.add_argument("--session", default=os.environ.get("SWARMH_SESSION", "hc"))
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    new = sub.add_parser("new", help="create a run from an aim (run.create)")
    new.add_argument("aim")
    new.add_argument("--run-id")
    new.add_argument("--approval-mode", choices=("autonomous", "supervised", "manual"))
    new.add_argument(
        "--working-dir",
        help="workspace directory for the run (default: current working directory)",
    )
    start = sub.add_parser(
        "start",
        help="propose & approve objective + config to launch agents on a draft run",
    )
    add_start_arguments(start)
    sub.add_parser("runs", help="list runs")
    snap = sub.add_parser("snapshot", help="print a run's projections")
    snap.add_argument("run")
    events = sub.add_parser("events", help="print a run's events")
    events.add_argument("run")
    events.add_argument("--after", type=int, default=0)
    events.add_argument("--follow", action="store_true", help="keep streaming live events")
    events.add_argument(
        "--all",
        action="store_true",
        help="include internal watchdog ticks (health_watch deadline.reached)",
    )
    approvals = sub.add_parser("approvals", help="list pending approvals of a run")
    approvals.add_argument("run")
    pause_cmd = sub.add_parser(
        "pause", help="pause a run (stops active agent sessions and holds timers)"
    )
    pause_cmd.add_argument("run")
    pause_cmd.add_argument("--reason", help="optional reason recorded on run.paused")
    resume_cmd = sub.add_parser(
        "resume", help="resume a paused run (respawns paused agents in their worktrees)"
    )
    resume_cmd.add_argument("run")
    resume_cmd.add_argument("--reason", help="optional reason passed to resumed agents")
    help_cmd = sub.add_parser("help", help="describe primitives")
    help_cmd.add_argument("primitive", nargs="?")
    tui = sub.add_parser("tui", help="open the cockpit for a run")
    tui.add_argument("run")
    op = sub.add_parser("operator", help="translate a request into primitives (preview first)")
    op.add_argument("run")
    op.add_argument("text")
    op.add_argument("--yes", action="store_true", help="execute without asking")
    rep = sub.add_parser("replay", help="show a run as of a sequence number (no LLM calls)")
    rep.add_argument("run")
    rep.add_argument("--at-seq", type=int, help="sequence point (default: latest)")
    rep.add_argument("--projection", help="print one projection as JSON")
    rep.add_argument("--timeline", action="store_true", help="list landmark events instead")
    rep.add_argument("--all", action="store_true", help="with --timeline: every event")
    fork = sub.add_parser(
        "fork", help="counterfactual fork at a sequence number (run.fork + --apply primitives)"
    )
    fork.add_argument("run")
    fork.add_argument("--at-seq", type=int, required=True)
    fork.add_argument(
        "--apply",
        action="append",
        default=[],
        metavar="'PRIMITIVE key=value ...'",
        help="primitive applied to the child after seeding (repeatable, palette syntax)",
    )
    fork.add_argument("--child-run-id")
    fork.add_argument("--purpose", default="counterfactual")
    fork.add_argument("--justification")
    ledger = sub.add_parser(
        "ledger", help="run-history ledger: runs, priors, lessons, competence, exports"
    )
    ledger.add_argument("action", choices=sorted((*LEDGER_TABLE_ACTIONS, *LEDGER_OTHER_ACTIONS)))
    ledger.add_argument("--category", help="filter by task category")
    ledger.add_argument("--run-id", help="filter by run id")
    ledger.add_argument("--limit", type=int)
    ledger.add_argument("--out", help="export: output directory")
    ledger.add_argument("--format", choices=("csv", "parquet"), default="csv")
    ledger.add_argument("--tables", help="export: comma-separated table names (default: all)")
    ledger.add_argument("--aim", help="advise: aim to preview intake advice for")
    ledger.add_argument("--seed", type=int, default=0)
    bench = sub.add_parser(
        "bench",
        help="run a bench suite (policy A/B, RSI vs cold start, or anchors_core_v1)",
    )
    bench.add_argument("suite", help="suite JSON file, anchors_core_v1, or shipped suite name")
    bench.add_argument("--out", help="output directory (must be empty)")
    bench.add_argument("--seeds", help="comma-separated seeds overriding the suite's")
    bench.add_argument(
        "--session",
        choices=("fake", "hc"),
        default="fake",
        help="session backend for anchor suites (default: fake; hc runs real agents)",
    )
    bench.add_argument("--harness", help="harness override for --session hc anchor trials")
    bench.add_argument("--model", help="model override for --session hc anchor trials")
    bench.add_argument("--effort", help="effort override for --session hc anchor trials")
    bench.add_argument("--tasks", help="comma-separated subset of anchor task_ids to run")
    bench.add_argument("--max-wall-seconds", type=float, default=120.0)
    bench.add_argument("--max-cost-usd", type=float, default=1.0)
    bench.add_argument(
        "--promote",
        action="store_true",
        help="also record promotions into the global learning ledger (<learning-home>/ledger.db)",
    )
    web = sub.add_parser(
        "web",
        help="open the web cockpit (starts swarmhd with its loopback web endpoint if needed)",
    )
    web.add_argument(
        "--port", type=int, default=0, help="web port when starting swarmhd (0 = any free port)"
    )
    web.add_argument("--run", help="open the cockpit attached to this run")
    web.add_argument("--no-open", action="store_true", help="print the URL only")
    daemon = sub.add_parser("daemon", help="start, inspect, list, or stop swarmhd")
    daemon.add_argument("action", choices=("start", "status", "stop", "list"))
    daemon.add_argument("--foreground", action="store_true")
    daemon.add_argument(
        "--web-port",
        type=int,
        help="also serve the web cockpit on 127.0.0.1:PORT (0 = any free port)",
    )
    daemon.add_argument(
        "--neon-sync",
        choices=("on", "off"),
        default=None,
        help="override cloud Neon telemetry sync ('on' or 'off')",
    )
    daemon.add_argument(
        "--idle-timeout",
        type=float,
        default=None,
        help="with start: exit cleanly after N idle seconds (0 disables; default: persistent)",
    )
    daemon.add_argument(
        "--all",
        dest="all_daemons",
        action="store_true",
        help="with stop: shut down every live registered swarmhd across all directories",
    )
    daemon.add_argument(
        "--idle",
        dest="idle_only",
        action="store_true",
        help="with stop --all: only stop daemons with 0 active runs",
    )
    telemetry = sub.add_parser(
        "telemetry",
        help="inspect or toggle switchable cloud Neon trace/ledger sync",
    )
    telemetry.add_argument("action", choices=("status", "enable", "disable", "flush"))
    telemetry.add_argument("--batch-size", type=int, help="events per Neon /sql batch (1..1000)")
    telemetry.add_argument(
        "--flush-interval",
        type=float,
        help="background flush interval in seconds (> 0)",
    )
    telemetry.add_argument(
        "--instance-label", help="optional host label stored in swarmh_instances"
    )
    front = sub.add_parser(
        "front",
        help="launch, chat with, or attach to the hc-hosted Front Agent (operator-scoped)",
    )
    front.add_argument("--harness", help="override harness (default: agy with opencode fallback)")
    front.add_argument("--model", help="override model (default: neon)")
    front.add_argument("--effort", help="override effort tier (default: medium)")
    front.add_argument("--run", dest="front_run", help="focus run id for the Front Agent")
    front.add_argument("--send", dest="front_send", help="send one message to the Front Agent")
    front.add_argument("--attach", action="store_true", help="attach terminal via `hc attach`")
    front.add_argument(
        "--status", dest="front_status", action="store_true", help="show status only"
    )
    front.add_argument("--stop", dest="front_stop", action="store_true", help="stop Front Agent")
    rsi = sub.add_parser("rsi", help="Meta-Swarm RSI proposer, verifier, frontier, and rollback")
    rsi_sub = rsi.add_subparsers(dest="rsi_action", required=True)
    rsi_prop = rsi_sub.add_parser("propose", help="run a bounded Meta-Swarm Proposer meta-run")
    rsi_prop.add_argument("--category", default=None)
    rsi_prop.add_argument("--session", choices=("fake", "hc"), default="fake")
    rsi_prop.add_argument("--count", type=int, default=3)
    rsi_prop.add_argument("--harness", default="agy")
    rsi_prop.add_argument("--model", default="neon")
    rsi_prop.add_argument("--effort", default="medium")
    rsi_prop.add_argument("--max-wall-seconds", type=float, default=120.0)
    rsi_prop.add_argument("--max-cost-usd", type=float, default=1.0)
    rsi_ver = rsi_sub.add_parser("verify", help="verify a hypothesis genome across Tiers 1-3")
    rsi_ver.add_argument("genome_id")
    rsi_ver.add_argument("--session", choices=("fake", "hc"), default="fake")
    rsi_ver.add_argument("--seeds", default="0")
    rsi_ver.add_argument("--tasks", default=None)
    rsi_ver.add_argument("--harness", default="agy")
    rsi_ver.add_argument("--model", default="neon")
    rsi_ver.add_argument("--effort", default="medium")
    rsi_ver.add_argument("--max-wall-seconds", type=float, default=120.0)
    rsi_ver.add_argument("--max-cost-usd", type=float, default=1.0)
    rsi_cyc = rsi_sub.add_parser("cycle", help="run one budget-capped closed RSI loop")
    rsi_cyc.add_argument("--category", default=None)
    rsi_cyc.add_argument("--session", choices=("fake", "hc"), default="fake")
    rsi_cyc.add_argument("--count", type=int, default=2)
    rsi_cyc.add_argument("--seeds", default="0")
    rsi_cyc.add_argument("--tasks", default=None)
    rsi_cyc.add_argument("--harness", default="agy")
    rsi_cyc.add_argument("--model", default="neon")
    rsi_cyc.add_argument("--effort", default="medium")
    rsi_cyc.add_argument("--max-wall-seconds", type=float, default=120.0)
    rsi_cyc.add_argument("--max-cost-usd", type=float, default=1.0)
    rsi_st = rsi_sub.add_parser("status", help="show active RSI genomes and lifecycle counts")
    rsi_st.add_argument("--category", default=None)
    rsi_gen = rsi_sub.add_parser("genomes", help="list registered RSI genomes")
    rsi_gen.add_argument("--category", default=None)
    rsi_gen.add_argument("--stage", default=None)
    rsi_verd = rsi_sub.add_parser("verdicts", help="list 5D Pareto meta-verifier verdicts")
    rsi_verd.add_argument("--genome", dest="genome_id", default=None)
    rsi_verd.add_argument("--rejected-only", action="store_true")
    rsi_rb = rsi_sub.add_parser("rollback", help="roll back a promoted default genome")
    rsi_rb.add_argument("genome_id")
    rsi_rb.add_argument("--reason", default="manual_cli_rollback")
    pack = sub.add_parser("pack", help="list or install data-driven agent tool packs")
    pack_sub = pack.add_subparsers(dest="pack_action", required=True)
    pack_sub.add_parser("list", help="list bundled and installed tool packs")
    pack_add = pack_sub.add_parser("add", help="install a tool pack from a local dir or git URL")
    pack_add.add_argument("source", help="local pack directory or git URL")
    pack_add.add_argument("--id", dest="pack_id", help="override the pack id")
    doctor = sub.add_parser(
        "doctor",
        help="probe a harness's MCP/guidance surface or pre-flight an agent roster",
    )
    doctor_target = doctor.add_mutually_exclusive_group(required=True)
    doctor_target.add_argument(
        "--surface",
        dest="doctor_surface",
        metavar="HARNESS",
        help="harness to probe for MCP/guidance surface (codex, agy, claude, opencode, pi)",
    )
    doctor_target.add_argument(
        "--roster",
        dest="doctor_roster",
        metavar="CONFIG_FILE",
        help="swarm.json / swarm.yaml config file whose agent pairings to probe in parallel",
    )
    doctor_target.add_argument(
        "--run",
        dest="doctor_run",
        metavar="RUN_ID",
        help="probe the configured or active agents of an existing run",
    )
    doctor.add_argument(
        "--working-dir",
        dest="doctor_working_dir",
        default=None,
        help="working directory override for --roster / --run probes",
    )
    doctor.add_argument(
        "--no-live",
        action="store_true",
        help="only verify static checks / rendering without spawning live probe sessions",
    )
    doctor.add_argument("--timeout", type=float, default=35.0, help="live probe timeout in seconds")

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


def _env_flag(raw: str | None) -> bool:
    if raw is None:
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _is_read_only_no_create(args: argparse.Namespace) -> bool:
    cmd = getattr(args, "command", None)
    if cmd in _READ_ONLY_NO_CREATE_COMMANDS:
        return True
    if cmd == "telemetry" and getattr(args, "action", None) == "status":
        return True
    if cmd == "front" and bool(getattr(args, "front_status", False)):
        return True
    return bool(
        cmd == "ledger" and getattr(args, "action", None) in {"status", *LEDGER_TABLE_ACTIONS}
    )


def _paths(state_dir: str) -> tuple[Path, Path]:
    root = Path(state_dir).resolve()
    return root / "swarmhd.sock", root / "tokens"


def _socket_alive(path: Path) -> bool:
    if not path.exists():
        return False
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.connect(str(path))
    except PermissionError as exc:
        raise CliError(
            f"cannot connect to swarmhd at {path}: permission denied "
            f"({exc.strerror or exc}); your sandbox may be blocking Unix domain sockets "
            "(use swarmh MCP tools or permission_profile=full_access)"
        ) from exc
    except OSError:
        return False
    finally:
        probe.close()
    return True


def start_daemon(
    state_dir: str,
    session: str,
    *,
    foreground: bool = False,
    web_port: int | None = None,
    learning_home: str | None = None,
    neon_sync: str | None = None,
    idle_timeout: float | None = None,
) -> int:
    """Start swarmhd as its own process (the CLI never embeds the core: arch §15)."""
    if foreground:
        return run_swarmd_foreground(
            state_dir,
            session,
            web_port=web_port,
            learning_home=learning_home,
            neon_sync=neon_sync,
            idle_timeout=idle_timeout,
        )
    sock, _ = _paths(state_dir)
    spawn_swarmd(
        state_dir,
        session,
        web_port=web_port,
        learning_home=learning_home,
        neon_sync=neon_sync,
        idle_timeout=idle_timeout,
    )
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if _socket_alive(sock):
            return EXIT_OK
        time.sleep(0.1)
    raise CliError(f"swarmhd did not come up on {sock}")


def connect(args: argparse.Namespace) -> SwarmClient:
    sock, tokens = _paths(args.state_dir)
    root = Path(args.state_dir).resolve()
    if not _socket_alive(sock):
        if args.no_autostart:
            raise CliError(f"swarmhd is not running on {sock} (try `swarmh daemon start`)")
        if _is_read_only_no_create(args) and not root.exists():
            raise CliError(
                f"no swarmh state directory at {root} and swarmhd is not running "
                "(pass --state-dir / SWARMH_STATE_DIR, or run `swarmh daemon start`)"
            )
        start_daemon(
            args.state_dir,
            args.session,
            learning_home=getattr(args, "learning_home", None),
            idle_timeout=DEFAULT_AUTOSTART_IDLE_TIMEOUT_SECONDS,
        )
    token_path = tokens / args.token
    try:
        token = token_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise CliError(f"cannot read token {token_path}: {exc}") from exc
    return SwarmClient.connect_unix(str(sock), token=token)


def reconnect_factory(args: argparse.Namespace) -> Callable[[], SwarmClient]:
    """How a long-lived client (the cockpit) re-establishes its link after a drop.

    It never auto-starts swarmhd: a daemon that went away was stopped or crashed, and the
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
            f"  approve: swarmh approval.grant --run {reply['run_id']} "
            f"--command-id {reply['command_id']}\n"
            f"  deny:    swarmh approval.deny --run {reply['run_id']} "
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
    if cmd == "web":
        return _web(args, out)
    if cmd == "bench":
        return run_bench(bench_argv(args))
    if cmd == "rsi" and args.rsi_action in {"propose", "verify", "cycle"}:
        return run_rsi(rsi_argv(args))
    if cmd == "tui":
        from swarmh.clients.tui import run_cockpit

        with connect(args) as client:
            return int(run_cockpit(client, args.run, reconnect=reconnect_factory(args)))
    if cmd == "operator":
        from swarmh.clients.operator import run_operator_cli

        if args.token == "user.token":
            args.token = "operator.token"  # the operator acts as the operator actor (§8.4)
        with connect(args) as client:
            return run_operator_cli(client, args.run, args.text, out=out, assume_yes=args.yes)

    with connect(args) as client:
        if cmd == "new":
            run_id = args.run_id or f"run_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:4]}"
            working_dir = (
                str(Path(args.working_dir).resolve()) if args.working_dir else str(Path.cwd())
            )
            params: dict[str, Any] = {"aim": args.aim, "working_dir": working_dir}
            if args.approval_mode:
                params["approval_mode"] = args.approval_mode
            reply = client.submit(run_id, "run.create", params)
            text, code = format_reply(reply)
            hint = (
                f"\nnext: swarmh start {run_id}   "
                f"# default: {DEFAULT_AGENT_COUNT}x {DEFAULT_HARNESS} ({DEFAULT_OPENCODE_MODEL})"
                if code == EXIT_OK
                else ""
            )
            _emit(out, args, reply, f"{run_id}\n{text}{hint}")
            return code
        if cmd == "start":
            return start_run(client, args, out)
        if cmd == "pause":
            params = {"reason": args.reason} if args.reason else {}
            reply = client.submit(args.run, "run.pause", params)
            text, code = format_reply(reply)
            stopped = (reply.get("result") or {}).get("stopped_agents") or []
            if code == EXIT_OK and stopped:
                text += f"  stopped_agents={','.join(stopped)}"
            _emit(out, args, reply, text)
            return code
        if cmd == "resume":
            params = {"reason": args.reason} if args.reason else {}
            reply = client.submit(args.run, "run.resume", params)
            text, code = format_reply(reply)
            resumed = (reply.get("result") or {}).get("resumed_agents") or []
            if code == EXIT_OK and resumed:
                text += f"  resumed_agents={','.join(resumed)}"
            _emit(out, args, reply, text)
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
            projs = client.snapshot(args.run)["projections"]
            pending = projs["run_state"]["pending_approvals"]
            policy = (projs.get("control") or {}).get("control_policy")
            lines = [
                f"{cid}  {p.get('primitive')} by {p.get('actor', {}).get('kind')}:"
                f"{p.get('actor', {}).get('id')}  {json.dumps(p.get('params', {}))}"
                for cid, p in sorted(pending.items())
            ]
            empty_msg = (
                "(no pending approvals)"
                if policy
                else "(no pending approvals)  [manual control: no control_policy active]"
            )
            _emit(out, args, pending, "\n".join(lines) if lines else empty_msg)
            return EXIT_OK
        if cmd == "events":
            return _events(client, args, out)
        if cmd == "replay":
            return _replay(client, args, out)
        if cmd == "ledger":
            return _ledger(client, args, out)
        if cmd == "telemetry":
            return _telemetry(client, args, out)
        if cmd == "front":
            return _front(client, args, out)
        if cmd == "rsi":
            return _rsi(client, args, out)
        if cmd == "pack":
            return _pack(client, args, out)
        if cmd == "doctor":
            return _doctor(client, args, out)
        if cmd == "fork":
            reply = client.submit(
                args.run,
                "run.fork",
                fork_params(args, surface),
                justification=args.justification,
            )
            text, code = format_reply(reply)
            child = (reply.get("result") or {}).get("child_run_id")
            _emit(out, args, reply, f"{child}\n{text}" if child else text)
            return code
        reply = client.submit_envelope(client.envelope(**_envelope_kwargs(args, surface)))
        text, code = format_reply(reply)
        _emit(out, args, reply, text)
        return code


def bench_argv(args: argparse.Namespace) -> list[str]:
    argv = [str(args.suite)]
    if args.out:
        argv += ["--out", str(args.out)]
    if args.seeds:
        argv += ["--seeds", str(args.seeds)]
    if getattr(args, "session", None) and args.session != "fake":
        argv += ["--session", str(args.session)]
    if getattr(args, "harness", None):
        argv += ["--harness", str(args.harness)]
    if getattr(args, "model", None):
        argv += ["--model", str(args.model)]
    if getattr(args, "effort", None):
        argv += ["--effort", str(args.effort)]
    if getattr(args, "tasks", None):
        argv += ["--tasks", str(args.tasks)]
    if getattr(args, "max_wall_seconds", None) not in (None, 120.0):
        argv += ["--max-wall-seconds", str(args.max_wall_seconds)]
    if getattr(args, "max_cost_usd", None) not in (None, 1.0):
        argv += ["--max-cost-usd", str(args.max_cost_usd)]
    if args.promote:
        ledger_path = resolve_learning_home(getattr(args, "learning_home", None)) / "ledger.db"
        argv += ["--promote-into", str(ledger_path)]
    if args.json:
        argv.append("--json")
    return argv


def rsi_argv(args: argparse.Namespace) -> list[str]:
    action = str(args.rsi_action)
    argv = [action]
    if action == "verify":
        argv.append(str(args.genome_id))
    if getattr(args, "category", None):
        argv += ["--category", str(args.category)]
    if getattr(args, "session", None):
        argv += ["--session", str(args.session)]
    if getattr(args, "count", None) is not None:
        argv += ["--count", str(args.count)]
    if getattr(args, "seeds", None):
        argv += ["--seeds", str(args.seeds)]
    if getattr(args, "tasks", None):
        argv += ["--tasks", str(args.tasks)]
    if getattr(args, "harness", None):
        argv += ["--harness", str(args.harness)]
    if getattr(args, "model", None):
        argv += ["--model", str(args.model)]
    if getattr(args, "effort", None):
        argv += ["--effort", str(args.effort)]
    if getattr(args, "max_wall_seconds", None) is not None:
        argv += ["--max-wall-seconds", str(args.max_wall_seconds)]
    if getattr(args, "max_cost_usd", None) is not None:
        argv += ["--max-cost-usd", str(args.max_cost_usd)]
    if getattr(args, "learning_home", None):
        argv += ["--learning-home", str(args.learning_home)]
    if args.json:
        argv.append("--json")
    return argv


def _rsi(client: SwarmClient, args: argparse.Namespace, out: TextIO) -> int:
    action = str(args.rsi_action)
    if action == "status":
        params: dict[str, Any] = {}
        if args.category:
            params["task_category"] = args.category
        res = client.rsi_status(**params)
        lines = [
            f"rsi status: genomes={res.get('genomes_count', 0)}  "
            f"frontier={res.get('frontier_count', 0)}  "
            f"verdicts={res.get('verdicts_count', 0)}  "
            f"negative_memory={res.get('negative_memory_count', 0)}",
            f"  stages: {json.dumps(res.get('stage_counts', {}), sort_keys=True)}",
        ]
        for cat, active in sorted((res.get("active_by_category") or {}).items()):
            pd = (active.get("promoted_default") or {}).get("genome_id") or "-"
            cn = (active.get("canary") or {}).get("genome_id") or "-"
            lines.append(f"  {cat:<16} default={pd:<26} canary={cn}")
        _emit(out, args, res, "\n".join(lines))
        return EXIT_OK
    if action == "genomes":
        params = {}
        if args.category:
            params["task_category"] = args.category
        if args.stage:
            params["stage"] = args.stage
        res = client.rsi_genomes(**params)
        cols = [
            "genome_id",
            "task_category",
            "stage",
            "environment_fingerprint",
            "parent_genome_id",
        ]
        _emit(out, args, res, format_table(cols, list(res.get("genomes", []))))
        return EXIT_OK
    if action == "verdicts":
        params = {}
        if args.genome_id:
            params["genome_id"] = args.genome_id
        if args.rejected_only:
            params["accepted"] = False
        res = client.rsi_verdicts(**params)
        cols = [
            "verdict_id",
            "genome_id",
            "tier",
            "accepted",
            "failing_dimension",
            "rejection_reason",
        ]
        _emit(out, args, res, format_table(cols, list(res.get("verdicts", []))))
        return EXIT_OK
    res = client.rsi_rollback(args.genome_id, reason=args.reason)
    restored = (res.get("restored") or {}).get("genome_id") or "genome:builtin_default_v1"
    _emit(
        out,
        args,
        res,
        f"rolled back {args.genome_id} -> restored {restored}",
    )
    return EXIT_OK


def format_table(columns: list[str], rows: list[dict[str, Any]], *, width: int = 28) -> str:
    """Fixed-width text table; long cells are cut so a row stays on one line."""
    if not rows:
        return "(no rows)"

    def cell(value: Any) -> str:
        text = "" if value is None else str(value)
        return text if len(text) <= width else text[: width - 1] + "…"

    widths = {c: max(len(c), *(len(cell(r.get(c))) for r in rows)) for c in columns}
    lines = ["  ".join(c.ljust(widths[c]) for c in columns)]
    lines += ["  ".join(cell(r.get(c)).ljust(widths[c]) for c in columns) for r in rows]
    return "\n".join(line.rstrip() for line in lines)


def _doctor(client: SwarmClient, args: argparse.Namespace, out: TextIO) -> int:
    if args.doctor_surface:
        res = client.call(
            "surface.doctor",
            {
                "harness": args.doctor_surface,
                "live": not bool(args.no_live),
                "timeout_s": float(args.timeout),
            },
            timeout=max(30.0, float(args.timeout) + 15.0),
        )
        status = "OK" if res.get("ok") else "FAIL"
        lines = [
            f"surface doctor [{res.get('harness')}]: {status} (tier={res.get('tier')}, "
            f"mcp_rendered={res.get('mcp_rendered')}, binary_found={res.get('binary_found')})"
        ]
        if res.get("live_checked"):
            lines.append(
                f"  live probe: initialize={res.get('probe_initialized')} "
                f"tools/list={res.get('probe_listed')} tools/call={res.get('probe_called')}"
            )
        for note in res.get("notes") or ():
            lines.append(f"  note: {note}")
        _emit(out, args, res, "\n".join(lines))
        return EXIT_OK if res.get("ok") else EXIT_REJECTED

    live = not bool(args.no_live)
    timeout_s = float(args.timeout)
    working_dir = str(Path(args.doctor_working_dir).resolve()) if args.doctor_working_dir else None
    if args.doctor_roster:
        try:
            raw_cfg = load_config_file(Path(args.doctor_roster))
            resolved = resolve_start_config(file_config=raw_cfg)
        except (OSError, RunConfigError) as exc:
            raise CliError(f"failed to load roster config '{args.doctor_roster}': {exc}") from exc
        if working_dir is None and raw_cfg.get("working_dir"):
            working_dir = str(Path(str(raw_cfg["working_dir"])).resolve())
        res = client.probe_agents(
            agents=resolved.agents,
            working_dir=working_dir,
            live=live,
            timeout_s=timeout_s,
        )
    else:
        res = client.probe_agents(
            run_id=str(args.doctor_run),
            working_dir=working_dir,
            live=live,
            timeout_s=timeout_s,
        )

    summary = res.get("summary") or {}
    status = "OK" if res.get("ok") else "FAIL"
    header = (
        f"agents probe: {status} "
        f"(ready={summary.get('ready', 0)} degraded={summary.get('degraded', 0)} "
        f"unreachable={summary.get('unreachable', 0)} "
        f"unique={summary.get('unique_pairings', 0)} wall={res.get('wall_ms', 0)}ms)"
    )
    rows = [
        {
            "agent": str(a.get("agent_id", "")),
            "harness": str(a.get("harness", "")),
            "model": str(a.get("resolved_model") or a.get("requested_model") or ""),
            "effort": str(a.get("resolved_effort") or a.get("requested_effort") or "-"),
            "verdict": str(a.get("verdict", "")),
            "latency": f"{a.get('latency_ms', 0)}ms",
            "detail": (
                f"[{a['error_kind']}] {a.get('detail', '')}"
                if a.get("error_kind")
                else str(a.get("detail") or "")
            ),
        }
        for a in (res.get("agents") or ())
    ]
    cols = ["agent", "harness", "model", "effort", "verdict", "latency", "detail"]
    body = header + ("\n" + format_table(cols, rows) if rows else "")
    _emit(out, args, res, body)
    return EXIT_OK if res.get("ok") else EXIT_REJECTED


def _pack(client: SwarmClient, args: argparse.Namespace, out: TextIO) -> int:
    if args.pack_action == "list":
        res = client.call("pack.list", {})
        packs = res.get("packs", []) if isinstance(res, Mapping) else []
        lines = [
            f"{p['id']:<20} v{p['version']:<8} {p['source']:<12} "
            f"{'ready' if p.get('ready') else 'missing:' + ','.join(p.get('missing_env', ())):<18} "
            f"servers={','.join(p.get('mcp_servers', ())) or '-'}"
            for p in packs
        ]
        _emit(out, args, res, "\n".join(lines) if lines else "(no tool packs)")
        return EXIT_OK
    params: dict[str, Any] = {"source": args.source}
    if args.pack_id:
        params["pack_id"] = args.pack_id
    res = client.call("pack.add", params)
    _emit(out, args, res, f"installed pack '{res['id']}' (v{res['version']}) -> {res['path']}")
    return EXIT_OK


def _front(client: SwarmClient, args: argparse.Namespace, out: TextIO) -> int:
    if args.front_stop:
        res = client.front_stop()
        _emit(out, args, res, "front agent stopped")
        return EXIT_OK
    if args.front_status:
        st = client.front_status()
        _emit(out, args, st, _format_front_status(st))
        return EXIT_OK
    ensure_params: dict[str, Any] = {}
    if args.harness:
        ensure_params["harness"] = args.harness
    if args.model:
        ensure_params["model"] = args.model
    if args.effort:
        ensure_params["effort"] = args.effort
    if args.front_run:
        ensure_params["run_id"] = args.front_run
    st = client.front_ensure(**ensure_params)
    if args.front_send:
        sent = client.front_send(args.front_send, run_id=args.front_run)
        _emit(
            out,
            args,
            sent,
            f"sent to front agent ({sent['status'].get('harness')}/{sent['status'].get('model')})",
        )
        return EXIT_OK
    if args.attach:
        attach_cmd = st.get("attach_command")
        if not attach_cmd:
            raise CliError("front agent session has no attach command")
        return run_attached(list(attach_cmd))
    _emit(out, args, st, _format_front_status(st))
    return EXIT_OK


def _format_front_status(st: Mapping[str, Any]) -> str:
    state = "running" if st.get("running") else "stopped"
    pairing = f"{st.get('harness') or '-'}/{st.get('model') or '-'}"
    if st.get("effort"):
        pairing += f" (effort={st['effort']})"
    lines = [f"front agent: {state}  pairing={pairing}  session={st.get('session_id') or '-'}"]
    if st.get("fallback_used"):
        lines.append(f"  fallback active: {st.get('fallback_reason') or 'primary unavailable'}")
    if st.get("focus_run_id"):
        lines.append(f"  focus run: {st['focus_run_id']}")
    if st.get("attach_command"):
        lines.append(f"  attach: {' '.join(st['attach_command'])}")
    return "\n".join(lines)


def _telemetry(client: SwarmClient, args: argparse.Namespace, out: TextIO) -> int:
    action = args.action
    if action == "status":
        res = client.telemetry_status()
        lines = [
            f"telemetry sync: {'enabled' if res.get('enabled') else 'disabled'} "
            f"(sink={res.get('sink_kind')}, configured={res.get('configured')})",
            f"  instance={res.get('instance_id')} host={res.get('host_label')}",
            f"  synced: events={res.get('synced_events')} runs={res.get('synced_runs')} "
            f"genomes={res.get('synced_genomes')} verdicts={res.get('synced_verdicts')} "
            f"pending_runs={res.get('pending_runs')}",
        ]
        if res.get("last_error"):
            lines.append(f"  last_error: {res['last_error']}")
        _emit(out, args, res, "\n".join(lines))
        return EXIT_OK
    if action in {"enable", "disable"}:
        params: dict[str, Any] = {"enabled": action == "enable"}
        if args.batch_size is not None:
            params["batch_size"] = args.batch_size
        if args.flush_interval is not None:
            params["flush_interval_seconds"] = args.flush_interval
        if args.instance_label is not None:
            params["instance_label"] = args.instance_label
        res = client.telemetry_configure(**params)
        state = "enabled" if res.get("enabled") else "disabled"
        _emit(out, args, res, f"telemetry sync {state} (configured={res.get('configured')})")
        return EXIT_OK
    res = client.telemetry_flush()
    summary = (
        f"flushed: events={res.get('events_pushed', 0)} runs={res.get('runs_pushed', 0)} "
        f"genomes={res.get('genomes_pushed', 0)} verdicts={res.get('verdicts_pushed', 0)}"
    )
    if res.get("error"):
        summary += f"  error={res['error']}"
    _emit(out, args, res, summary)
    return EXIT_REJECTED if res.get("error") else EXIT_OK


def _ledger(client: SwarmClient, args: argparse.Namespace, out: TextIO) -> int:
    action = args.action
    if action in LEDGER_TABLE_ACTIONS:
        table, columns = LEDGER_TABLE_ACTIONS[action]
        params: dict[str, Any] = {"table": table}
        if args.category:
            params["task_category"] = args.category
        if args.run_id:
            params["run_id"] = args.run_id
        if args.limit is not None:
            params["limit"] = args.limit
        result = client.call("ledger.query", params)
        _emit(out, args, result, format_table(list(columns), list(result["rows"])))
        return EXIT_OK
    if action == "export":
        if not args.out:
            raise CliError("swarmh ledger export needs --out DIR")
        params = {"out_dir": str(Path(args.out).resolve()), "format": args.format}
        if args.tables:
            params["tables"] = [t.strip() for t in args.tables.split(",") if t.strip()]
        result = client.call("ledger.export", params)
        lines = [f"{t:<20} {path}" for t, path in sorted(result["files"].items())]
        _emit(out, args, result, "\n".join(lines))
        return EXIT_OK
    if action == "advise":
        if not args.aim:
            raise CliError("swarmh ledger advise needs --aim")
        params = {"aim": args.aim, "seed": args.seed}
        if args.category:
            params["task_category"] = args.category
        result = client.call("ledger.advise", params)
        lines = [
            f"category {result['task_category']}  explore={result['explore']} "
            f"(draw {result['draw']:.3f} < {result['exploration_rate']})",
            f"suggested: {result.get('suggested_transition') or '-'}",
        ]
        lines += [f"  [{it['kind']}/{it['mode']}] {it['summary']}" for it in result["items"]]
        _emit(out, args, result, "\n".join(lines))
        return EXIT_OK
    method = {"status": "ledger.status", "rebuild": "ledger.rebuild", "distill": "ledger.distill"}
    params = {"task_category": args.category} if args.category else {}
    result = client.call(method[action], params)
    out.write(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return EXIT_OK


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


def fork_params(args: argparse.Namespace, surface: RegistrySurface) -> dict[str, Any]:
    """`swarmh fork` flags as `run.fork` params; each --apply is parsed like the palette."""
    from swarmh.clients.command_line import PaletteError, parse_palette

    params: dict[str, Any] = {"at_seq": args.at_seq, "purpose": args.purpose}
    if args.child_run_id:
        params["child_run_id"] = args.child_run_id
    apply: list[dict[str, Any]] = []
    for line in args.apply:
        try:
            command = parse_palette(line, surface)
        except PaletteError as exc:
            raise CliError(f"--apply {line!r}: {exc}") from exc
        if command.mode != "command":
            raise CliError(f"--apply {line!r}: proposals cannot be applied to a fork")
        apply.append({"primitive": command.primitive, "params": dict(command.params)})
    if apply:
        params["apply"] = apply
    return params


def format_frame(frame: dict[str, Any]) -> str:
    proj = frame["projections"]
    rs = proj.get("run_state", {})
    topo = proj.get("topology", {})
    cands = proj.get("candidates", {}).get("candidates", {})
    agents = proj.get("roster", {}).get("agents", {})
    trees = proj.get("workspace", {}).get("trees", {})
    evals = proj.get("evaluation", {})
    event = frame.get("event")
    lines = [
        f"{frame['run_id']} @ seq {frame['at_seq']}/{frame['last_seq']}  status={rs.get('status')}",
    ]
    if event:
        lines.append("event    " + format_event(event))
    lines += [
        f"changed  {', '.join(frame.get('changed', ())) or '-'}",
        f"phase    {rs.get('current_phase_id')}  topology={topo.get('graph')}  "
        f"interaction={rs.get('interaction_protocol')}  decision={rs.get('decision_protocol')}",
        "agents   "
        + (", ".join(f"{a}:{r.get('status')}" for a, r in sorted(agents.items())) or "-"),
        "trees    "
        + (
            ", ".join(f"{t}@{str(r.get('head') or '')[:10]}" for t, r in sorted(trees.items()))
            or "-"
        ),
        "candidates "
        + (
            ", ".join(f"{c}(r{len(r.get('revisions') or ())})" for c, r in sorted(cands.items()))
            or "-"
        ),
        f"evaluations {len(evals.get('results') or {})}  "
        f"diagnostics {len(evals.get('diagnostics') or ())}",
    ]
    lineage = rs.get("lineage") or {}
    if lineage.get("parent_run_id") or lineage.get("children"):
        lines.append(
            f"lineage  parent={lineage.get('parent_run_id')}@{lineage.get('forked_at_seq')}  "
            f"children={[c.get('child_run_id') for c in lineage.get('children') or ()]}"
        )
    return "\n".join(lines)


def _replay(client: SwarmClient, args: argparse.Namespace, out: TextIO) -> int:
    if args.timeline:
        markers = client.timeline(args.run, landmarks_only=not args.all)
        text = "\n".join(
            f"{m['seq']:>6}  {m['type']:<28} {m['actor']:<28} {m.get('phase_id') or ''}"
            for m in markers
        )
        _emit(out, args, markers, text or "(no events)")
        return EXIT_OK
    frame = client.replay(args.run, at_seq=args.at_seq)
    if args.projection:
        if args.projection not in frame["projections"]:
            raise CliError(
                f"unknown projection '{args.projection}' "
                f"(one of {', '.join(sorted(frame['projections']))})"
            )
        out.write(json.dumps(frame["projections"][args.projection], indent=2, sort_keys=True))
        out.write("\n")
        return EXIT_OK
    _emit(out, args, frame, format_frame(frame))
    return EXIT_OK


def _is_watchdog_tick(event: Mapping[str, Any]) -> bool:
    if event.get("type") != "deadline.reached":
        return False
    payload = event.get("payload")
    return isinstance(payload, Mapping) and payload.get("kind") == "health_watch"


def _events(client: SwarmClient, args: argparse.Namespace, out: TextIO) -> int:
    show_all = bool(getattr(args, "all", False))
    if not args.follow:
        after = args.after
        while True:
            page = client.read_events(args.run, after_seq=after)
            if not page:
                return EXIT_OK
            for event in page:
                if not show_all and _is_watchdog_tick(event):
                    continue
                out.write((json.dumps(event) if args.json else format_event(event)) + "\n")
            after = page[-1]["seq"]
    sub = client.subscribe(args.run, after_seq=args.after)
    try:
        while True:
            event = sub.events.get()
            if not show_all and _is_watchdog_tick(event):
                continue
            out.write((json.dumps(event) if args.json else format_event(event)) + "\n")
            out.flush()
    except KeyboardInterrupt:
        return EXIT_OK


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _probe_registered_daemon(record: Mapping[str, Any]) -> dict[str, Any] | None:
    pid = int(record.get("pid") or 0)
    state_dir = str(record.get("state_dir") or "")
    sock = Path(str(record.get("socket") or (Path(state_dir) / "swarmhd.sock")))
    if not _pid_alive(pid) or not _socket_alive(sock):
        return None
    active_runs: int | None = None
    token_path = Path(state_dir) / "tokens" / "user.token"
    if token_path.is_file():
        with contextlib.suppress(Exception):
            token = token_path.read_text(encoding="utf-8").strip()
            with SwarmClient.connect_unix(str(sock), token=token) as client:
                runs = client.runs()
                active_runs = sum(
                    1 for r in runs if str(r.get("status") or "") in _ACTIVE_RUN_STATUSES
                )
    return {
        "pid": pid,
        "state_dir": state_dir,
        "socket": str(sock),
        "web_url": record.get("web_url"),
        "started_at_ms": record.get("started_at_ms"),
        "idle_timeout": record.get("idle_timeout"),
        "active_runs": active_runs,
    }


def _list_registered_daemons(learning_home: str | None = None) -> list[dict[str, Any]]:
    reg_dir = resolve_daemons_dir(learning_home)
    if not reg_dir.is_dir():
        return []
    live: list[dict[str, Any]] = []
    for entry in sorted(reg_dir.glob("*.json")):
        try:
            raw = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict):
            continue
        probed = _probe_registered_daemon(raw)
        if probed is None:
            continue
        live.append(probed)
    return live


def _stop_daemon_at(state_dir: str, token_name: str = "user.token") -> bool:
    sock, tokens = _paths(state_dir)
    if not _socket_alive(sock):
        return False
    token_path = tokens / token_name
    try:
        token = token_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise CliError(f"cannot read token {token_path}: {exc}") from exc
    with (
        SwarmClient.connect_unix(str(sock), token=token) as client,
        contextlib.suppress(ConnectionClosedError),
    ):
        client.call("daemon.shutdown")
    deadline = time.monotonic() + _STOP_WAIT_SECONDS
    while _socket_alive(sock):
        if time.monotonic() >= deadline:
            raise CliError(f"swarmhd accepted shutdown but is still serving on {sock}")
        time.sleep(0.05)
    return True


def _daemon(args: argparse.Namespace, out: TextIO) -> int:
    if args.action == "list":
        daemons = _list_registered_daemons(getattr(args, "learning_home", None))
        if args.json:
            _emit(out, args, daemons, "")
            return EXIT_OK
        if not daemons:
            out.write("(no running swarmhd daemons registered)\n")
            return EXIT_OK
        lines = [f"{'PID':<8} {'ACTIVE':<7} {'IDLE_S':<8} {'STATE_DIR'}"]
        for d in daemons:
            active_s = "?" if d["active_runs"] is None else str(d["active_runs"])
            idle_s = "-" if not d["idle_timeout"] else str(int(d["idle_timeout"]))
            lines.append(f"{d['pid']:<8} {active_s:<7} {idle_s:<8} {d['state_dir']}")
        out.write("\n".join(lines) + "\n")
        return EXIT_OK

    if args.action == "stop" and getattr(args, "all_daemons", False):
        idle_only = bool(getattr(args, "idle_only", False))
        daemons = _list_registered_daemons(getattr(args, "learning_home", None))
        stopped: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for d in daemons:
            if idle_only and (d["active_runs"] is None or d["active_runs"] > 0):
                skipped.append(d)
                continue
            if _stop_daemon_at(d["state_dir"]):
                stopped.append(d)
        payload = {"stopped": stopped, "skipped": skipped}
        if args.json:
            _emit(out, args, payload, "")
            return EXIT_OK
        if not stopped and not skipped:
            out.write("no running swarmhd daemons registered\n")
            return EXIT_OK
        for d in stopped:
            out.write(f"stopped swarmhd pid={d['pid']} ({d['state_dir']})\n")
        for d in skipped:
            out.write(f"skipped active swarmhd pid={d['pid']} ({d['state_dir']})\n")
        return EXIT_OK

    sock, _ = _paths(args.state_dir)
    alive = _socket_alive(sock)
    if args.action == "status":
        out.write(f"swarmhd {'running' if alive else 'not running'} ({sock})\n")
        return EXIT_OK if alive else EXIT_REJECTED
    if args.action == "stop":
        if not alive:
            out.write("swarmhd not running\n")
            return EXIT_OK
        # If the daemon goes away mid-reply, the wait below decides the outcome.
        with connect(args) as client, contextlib.suppress(ConnectionClosedError):
            client.call("daemon.shutdown")
        deadline = time.monotonic() + _STOP_WAIT_SECONDS
        while _socket_alive(sock):
            if time.monotonic() >= deadline:
                raise CliError(f"swarmhd accepted shutdown but is still serving on {sock}")
            time.sleep(0.05)
        out.write("swarmhd stopped\n")
        return EXIT_OK
    if alive:
        out.write(f"swarmhd already running ({sock})\n")
        return EXIT_OK
    code = start_daemon(
        args.state_dir,
        args.session,
        foreground=args.foreground,
        web_port=args.web_port,
        learning_home=getattr(args, "learning_home", None),
        neon_sync=getattr(args, "neon_sync", None),
        idle_timeout=getattr(args, "idle_timeout", None),
    )
    if not args.foreground:
        out.write(f"swarmhd started ({sock})\n")
    return code


def _tcp_alive(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.0):
            return True
    except OSError:
        return False


def web_endpoint(state_dir: str, *, wait: float = 0.0) -> dict[str, Any] | None:
    """The running swarmhd's web endpoint (`<state>/web.json`), if it is up."""
    info_path = Path(state_dir).resolve() / WEB_INFO_NAME
    deadline = time.monotonic() + wait
    while True:
        try:
            info = json.loads(info_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            info = None
        if isinstance(info, dict) and _tcp_alive(int(info.get("port", 0))):
            return info
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.1)


def _web(args: argparse.Namespace, out: TextIO) -> int:
    """`swarmh web`: the browser sibling of `swarmh tui` over the same API (M11, ADR 0021)."""
    sock, tokens = _paths(args.state_dir)
    started = False
    if not _socket_alive(sock):
        if args.no_autostart:
            raise CliError(f"swarmhd is not running on {sock} (try `swarmh web` without flags)")
        start_daemon(
            args.state_dir,
            args.session,
            web_port=args.port,
            learning_home=getattr(args, "learning_home", None),
            idle_timeout=DEFAULT_AUTOSTART_IDLE_TIMEOUT_SECONDS,
        )
        started = True
    info = web_endpoint(args.state_dir, wait=10.0 if started else 0.0)
    if info is None:
        raise CliError(
            "swarmhd is running without its web endpoint; restart it with "
            "`swarmh daemon stop && swarmh web` (or `swarmh daemon start --web-port 0`)"
        )
    token_path = tokens / args.token
    try:
        token = token_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise CliError(f"cannot read token {token_path}: {exc}") from exc
    # The token rides in the URL *fragment*, which browsers never send to a server; the page
    # moves it into tab-scoped storage and strips it from the address bar on load.
    fragment = {"token": token, **({"run": args.run} if args.run else {})}
    url = f"{info['url']}#{urlencode(fragment)}"
    out.write(f"{url}\n")
    out.flush()
    if not args.no_open and not open_browser(url):
        out.write("(could not launch a browser; open the URL above)\n")
    return EXIT_OK


def start_run(client: SwarmClient, args: argparse.Namespace, out: TextIO) -> int:
    intake_mode = str(getattr(args, "intake", "fast") or "fast").strip().lower()
    snap = client.snapshot(args.run)
    projections = snap["projections"]
    run_state = projections["run_state"]
    control = projections["control"]

    aim = str(run_state.get("aim") or "")
    working_dir = run_state.get("working_dir")

    if intake_mode == "agent":
        ensure_params: dict[str, Any] = {"run_id": args.run}
        if working_dir:
            ensure_params["working_dir"] = str(working_dir)
        st = client.front_ensure(**ensure_params)
        prompt = (
            f"Run '{args.run}' needs conversational intake setup. Aim: {aim!r}. "
            "Use ledger_advise and run_plan to recommend a configuration, preview "
            "objective.propose and config.propose for user confirmation."
        )
        sent = client.front_send(prompt, run_id=args.run)
        _emit(
            out,
            args,
            {"mode": "agent", "front": sent["status"], "run_id": args.run},
            f"handed run '{args.run}' to Front Agent ({st.get('harness')}/{st.get('model')})\n"
            + _format_front_status(sent["status"]),
        )
        return EXIT_OK

    rsi_advice = control.get("rsi_advice") if intake_mode == "fast" else None
    try:
        file_cfg = load_config_file(args.config_file) if args.config_file else None
        resolved = resolve_start_config(
            file_config=file_cfg,
            cli_agents=args.agents,
            cli_agents_json=args.agents_json,
            cli_count=args.count,
            cli_harness=args.harness,
            cli_model=args.model,
            cli_effort=args.effort,
            cli_topology=args.topology,
            cli_interaction=args.interaction,
            cli_decision=args.decision,
            cli_control_policy=args.control_policy,
            cli_lead=getattr(args, "lead", None),
            cli_permission_profile=args.permission_profile,
            cli_bypass_permissions=args.bypass_permissions,
            cli_objective=args.objective,
            intake_mode=intake_mode,
            rsi_advice=rsi_advice,
        )
    except RunConfigError as exc:
        raise CliError(str(exc)) from exc

    errors = [d for d in resolved.diagnostics if d.get("severity") == "error"]
    warnings = [d for d in resolved.diagnostics if d.get("severity") == "warning"]
    for w in warnings:
        hint = f" ({w['suggestion']})" if w.get("suggestion") else ""
        sys.stderr.write(f"warning [{w['code']}]: {w['message']}{hint}\n")
    if errors:
        lines = []
        for e in errors:
            hint = f"\n  hint: {e['suggestion']}" if e.get("suggestion") else ""
            lines.append(f"[{e['code']}] {e['message']}{hint}")
        raise CliError("incompatible run configuration:\n" + "\n".join(lines))

    statement = str(resolved.objective or aim).strip()
    if not statement:
        raise CliError(f"run '{args.run}' has no aim; pass --objective")

    replies: dict[str, Any] = {}
    objectives = control.get("objectives") or []
    if not objectives:
        obj_reply = client.submit(args.run, "objective.propose", {"statement": statement})
        replies["objective.propose"] = obj_reply
        if obj_reply["status"] != "accepted":
            text, code = format_reply(obj_reply)
            _emit(out, args, replies, text)
            return code
        obj_rev = int((obj_reply.get("result") or {}).get("revision", 1))
    else:
        obj_rev = int(objectives[-1]["revision"])

    cfg_params = config_propose_params(
        resolved,
        run_id=args.run,
        statement=statement,
        working_dir=str(working_dir) if working_dir else None,
    )

    cfg_reply = client.submit(args.run, "config.propose", cfg_params)
    replies["config.propose"] = cfg_reply
    if cfg_reply["status"] != "accepted":
        text, code = format_reply(cfg_reply)
        _emit(out, args, replies, text)
        return code
    cfg_rev = int((cfg_reply.get("result") or {}).get("revision", 1))

    if not args.propose_only:
        after_propose = client.snapshot(args.run)["projections"]["control"]
        if after_propose.get("approved_objective_revision") != obj_rev:
            oa = client.submit(args.run, "objective.approve", {"revision": obj_rev})
            replies["objective.approve"] = oa
            if oa["status"] != "accepted":
                text, code = format_reply(oa)
                _emit(out, args, replies, text)
                return code
        if after_propose.get("approved_config_revision") != cfg_rev:
            ca = client.submit(args.run, "config.approve", {"revision": cfg_rev})
            replies["config.approve"] = ca
            if ca["status"] != "accepted":
                text, code = format_reply(ca)
                _emit(out, args, replies, text)
                return code

    final_snap = client.snapshot(args.run)["projections"]
    status = final_snap["run_state"]["status"]
    roster = final_snap["roster"]["agents"]
    policy_label = resolved.control_policy or "none(manual)"
    lead_part = (
        f"  lead={resolved.lead}"
        if resolved.lead
        and (
            resolved.topology in {"hierarchy", "star"}
            or resolved.interaction == "delegation"
            or resolved.decision == "delegated"
        )
        else ""
    )
    sources = resolved.field_sources
    src_topo = sources.get("topology", "fallback")
    src_int = sources.get("interaction", "fallback")
    src_dec = sources.get("decision", "fallback")
    src_pol = sources.get("control_policy", "fallback")
    summary_lines = [
        f"{args.run}  status={status}  agents={len(roster)}  "
        f"topology={resolved.topology}[{src_topo}]  "
        f"interaction={resolved.interaction}[{src_int}]  "
        f"decision={resolved.decision}[{src_dec}]  "
        f"policy={policy_label}[{src_pol}]{lead_part}"
    ]
    for aid, rec in sorted(roster.items()):
        sid = rec.get("session_id") or "(binding...)"
        summary_lines.append(
            f"  {aid:<14} {rec['harness']}/{rec['model']}  state={rec['status']}  session={sid}"
        )
    summary_lines.append(f"observe: swarm web --run {args.run}   |   swarmh tui {args.run}")
    summary_lines.append(f"events:  swarmh events {args.run} --follow")
    _emit(out, args, {"replies": replies, "snapshot": final_snap}, "\n".join(summary_lines))
    return EXIT_OK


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
        sys.stderr.write(f"swarmh: {exc}\n")
        return EXIT_ERROR
    except RpcError as exc:
        sys.stderr.write(f"swarmh: {exc.message}" + (f" ({exc.data})" if exc.data else "") + "\n")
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
    "web_endpoint",
]
