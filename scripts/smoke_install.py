"""Install a built wheel into a fresh virtualenv and drive the *installed* tools (M11, M18).

Usage: `python scripts/smoke_install.py [DIST_DIR_OR_WHEEL]` (default `dist/`).

What it proves, on the host OS it runs on, with no harness and no `hc` (fake session) in an
isolated temporary `XDG_DATA_HOME` and `XDG_CONFIG_HOME`:

1. the wheel installs into a clean venv with its declared dependencies (`pyyaml` only);
2. all four console scripts (`swarmh`, `swarmhd`, `swarmh-mcp`, `swarmh-front-mcp`) start;
3. `swarmh telemetry status` reports Neon sync disabled by default (zero network calls);
4. `swarmh front --help` works cleanly;
5. `swarmh rsi cycle --session fake` runs against packaged `anchors_core_v1` assets;
6. `swarmh daemon start --web-port 0` brings swarmhd up (socket + loopback web endpoint);
7. `swarmh new` + `swarmh start --intake fast` exercises Mode-A live RSI intake & run start;
8. `swarmh web --no-open` prints a tokened URL whose page and assets are served;
9. the installed SDK talks to swarmhd over the WebSocket (`runs.list` and `rsi.frontier`);
10. `swarmh daemon stop` shuts it down cleanly.

The CI `package` job and the release workflow run it; `docs/runbooks/install.md` mirrors it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections.abc import Sequence
from pathlib import Path

RUN_ID = "run_install_smoke"
_SDK_PROBE = """
import json, sys
from swarmh.sdk import SwarmClient
info = json.load(open(sys.argv[1]))
token = open(sys.argv[2]).read().strip()
with SwarmClient.connect_websocket(info["ws_url"], token=token) as client:
    runs = [r["run_id"] for r in client.runs()]
    frontier = client.rsi_frontier()
    print(json.dumps({"runs": runs, "genomes": len(frontier.get("genomes", []))}))
"""


class SmokeError(Exception):
    pass


def _find_wheel(target: Path) -> Path:
    if target.is_file() and target.suffix == ".whl":
        return target
    wheels = sorted(target.glob("swarmh-*.whl"))
    if not wheels:
        raise SmokeError(f"no swarmh wheel in {target} (run `task package` first)")
    return wheels[-1]


def _run(argv: Sequence[str], *, env: dict[str, str] | None = None, ok: bool = True) -> str:
    proc = subprocess.run(list(argv), capture_output=True, text=True, env=env, check=False)
    if ok and proc.returncode != 0:
        raise SmokeError(
            f"`{' '.join(argv)}` exited {proc.returncode}\n{proc.stdout}\n{proc.stderr}"
        )
    return proc.stdout


def _step(label: str) -> None:
    print(f"[smoke] {label}", flush=True)


def smoke(wheel: Path, work: Path) -> None:
    venv = work / "venv"
    bindir = venv / ("Scripts" if os.name == "nt" else "bin")
    python = bindir / "python"
    swarmh = str(bindir / "swarmh")
    swarmhd = str(bindir / "swarmhd")
    swarmh_mcp = str(bindir / "swarmh-mcp")
    swarmh_front_mcp = str(bindir / "swarmh-front-mcp")
    state = work / "state"

    _step(f"create venv at {venv}")
    _run([sys.executable, "-m", "venv", str(venv)])
    _step(f"install {wheel.name}")
    if shutil.which("uv"):
        _run(["uv", "pip", "install", "--quiet", "--python", str(python), str(wheel)])
    else:
        _run([str(python), "-m", "pip", "install", "--quiet", str(wheel)])

    _step("all 4 console scripts start (swarmh, swarmhd, swarmh-mcp, swarmh-front-mcp)")
    _run([swarmh, "--help"])
    _run([swarmhd, "--help"])
    _run([swarmh_mcp, "--help"])
    _run([swarmh_front_mcp, "--help"])
    _run([swarmh, "front", "--help"])
    if "run.create" not in _run([swarmh, "help"]):
        raise SmokeError("`swarmh help` does not list the registry's primitives")

    base = [swarmh, "--state-dir", str(state), "--session", "fake"]
    env = {k: v for k, v in os.environ.items() if not k.startswith("SWARMH_")}
    env["XDG_DATA_HOME"] = str(work / "xdg_data")
    env["XDG_CONFIG_HOME"] = str(work / "xdg_config")

    _step("swarmh rsi cycle --session fake (packaged anchors_core_v1)")
    rsi_out = _run(
        [
            *base,
            "--json",
            "rsi",
            "cycle",
            "--session",
            "fake",
            "--count",
            "1",
            "--tasks",
            "anchor_bugfix_jsonl",
        ],
        env=env,
    )
    rsi_data = json.loads(rsi_out)
    if not rsi_data.get("propose", {}).get("registered_genome_ids"):
        raise SmokeError(f"`swarmh rsi cycle` did not register a hypothesis genome: {rsi_data}")

    _step("swarmh daemon start --web-port 0")
    _run([*base, "daemon", "start", "--web-port", "0"], env=env)
    try:
        _step("swarmh telemetry status (disabled by default)")
        tel = json.loads(_run([*base, "--no-autostart", "--json", "telemetry", "status"], env=env))
        if tel.get("enabled") is not False:
            raise SmokeError(f"Expected telemetry disabled by default, got: {tel}")

        _step("create and start a run with Mode-A live RSI intake")
        _run(
            [*base, "--no-autostart", "new", "install smoke bugfix", "--run-id", RUN_ID],
            env=env,
        )
        start_out = _run(
            [
                *base,
                "--no-autostart",
                "start",
                RUN_ID,
                "--intake",
                "fast",
                "--count",
                "1",
                "--harness",
                "fake",
            ],
            env=env,
        )
        if RUN_ID not in start_out:
            raise SmokeError(f"`swarmh start` output missing {RUN_ID}: {start_out!r}")

        runs = json.loads(_run([*base, "--no-autostart", "--json", "runs"], env=env))
        if RUN_ID not in json.dumps(runs):
            raise SmokeError(f"`swarmh runs` does not list {RUN_ID}: {runs}")

        _step("swarmh web --no-open")
        url = _run([*base, "--no-autostart", "web", "--no-open", "--run", RUN_ID], env=env)
        page_url = url.strip().split("#", 1)[0]
        if "#token=" not in url or not page_url.startswith("http://127.0.0.1:"):
            raise SmokeError(f"unexpected web URL: {url!r}")
        for asset in ("", "app.js", "style.css"):
            with urllib.request.urlopen(page_url + asset, timeout=10) as resp:
                if resp.status != 200:
                    raise SmokeError(f"GET {page_url + asset} -> {resp.status}")

        _step("installed SDK over the WebSocket (runs + rsi.frontier)")
        out = _run(
            [
                str(python),
                "-c",
                _SDK_PROBE,
                str(state / "web.json"),
                str(state / "tokens" / "user.token"),
            ]
        )
        probe_data = json.loads(out)
        if RUN_ID not in probe_data.get("runs", []):
            raise SmokeError(f"WebSocket runs.list does not list {RUN_ID}: {probe_data!r}")
        if int(probe_data.get("genomes", 0)) < 1:
            raise SmokeError(f"WebSocket rsi.frontier missing cycle genomes: {probe_data!r}")
    finally:
        _step("swarmh daemon stop")
        _run([*base, "daemon", "stop"], env=env, ok=False)
    deadline = time.monotonic() + 10
    while (state / "swarmhd.sock").exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    if (state / "swarmhd.sock").exists():
        raise SmokeError("swarmhd did not stop")
    _step("OK")


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    target = Path(args[0] if args else "dist").resolve()
    try:
        wheel = _find_wheel(target)
        # Short base path: AF_UNIX socket paths are limited to ~104 bytes on macOS.
        short = "/tmp" if Path("/tmp").is_dir() else None
        with tempfile.TemporaryDirectory(prefix="sh-smoke-", dir=short) as work:
            smoke(wheel, Path(work))
    except SmokeError as exc:
        print(f"[smoke] FAILED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
