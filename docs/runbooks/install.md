# Install & first run

How to install Swarm Harness (`swarmh`) v0.x as a user, check that it works, and open the cockpit.
For contributor setup (`task check`, pre-commit) see [dev.md](dev.md). Credentials are covered in
[credentials.md](credentials.md); MCP and tool packs are covered in
[mcp-and-tool-packs.md](../guides/mcp-and-tool-packs.md).

## Platforms

| OS | Status (v0.x) | Notes |
| --- | --- | --- |
| Linux (x86_64, arm64) | Supported | CI: `task check` + wheel install smoke on `ubuntu-latest`. |
| macOS (Apple silicon, Intel) | Supported | CI: `task check` + wheel install smoke on `macos-latest`. |
| Windows | Use WSL 2 | The control transport is a Unix socket; a named-pipe transport is planned (arch §18.1). Inside WSL, follow the Linux steps. |

## Prerequisites

1. **Python 3.11 or newer.** `python3 --version`.
2. **An installer for Python tools:** [uv](https://docs.astral.sh/uv/) (recommended) or
   [pipx](https://pipx.pypa.io/).
3. **For real runs only: `hc`**, the session daemon that runs each agent harness in its own
   terminal session. `swarmh` starts and steers agents only through `hc`; it is a
   prerequisite, not a Python dependency. Install it by following `hc`'s own instructions and
   check `hc --version` is on your `PATH`.
4. **For real runs only: the agent harness CLIs you want in a run** (`claude`, `codex`,
   `opencode`, `pi`, `agy`), each installed and logged in the way its vendor documents. `swarmh`
   never asks for their credentials (see [credentials.md](credentials.md)).
5. **`git`** if runs use the git workspace (worktrees per agent).

You can try everything below without `hc` or any harness: `--session fake` runs `swarmhd` on a
deterministic in-process fake.

## Install

From a release (replace the version with the one you want):

```bash
uv tool install https://github.com/alberthupa/swarm_harness/releases/download/v0.1.0/swarmh-0.1.0-py3-none-any.whl
# or
pipx install https://github.com/alberthupa/swarm_harness/releases/download/v0.1.0/swarmh-0.1.0-py3-none-any.whl
```

From a git tag:

```bash
uv tool install "git+https://github.com/alberthupa/swarm_harness@v0.1.0"
```

Optional analytics extra (Parquet exports of the run ledger):

```bash
uv tool install "swarmh[analytics] @ git+https://github.com/alberthupa/swarm_harness@v0.1.0"
```

This puts three commands on your `PATH`: `swarmh` (the client), `swarmhd` (the daemon; the
client starts it for you), and `swarmh-mcp` (the agent-side stdio MCP bridge).

> **Note for local development installs:** build and install a **non-editable wheel**
> (`uv build --out-dir dist && uv tool install --force dist/swarmh-*.whl`) rather than `-e`, so
> sandboxed agents (such as `agy` or `codex`) never hit `ModuleNotFoundError` on source paths
> outside the run's working directory.

## Verify (no harness needed)

```bash
export SWARMH_STATE_DIR=~/.swarmh-try    # where swarmhd keeps its socket, tokens, store
swarmh --session fake daemon start --web-port 0
swarmh new "try swarmh" --run-id run_try
swarmh runs
swarmh web --run run_try                 # opens the web cockpit on that run (no --run: the New run form)
swarmh tui run_try                       # or the terminal cockpit (q to quit)
swarmh daemon stop
```

Expected: `daemon start` prints `swarmhd started (…/swarmhd.sock)`, `new` prints the run id and
`accepted`, `runs` lists `run_try`, and the web cockpit shows the run as a draft with a
`run.created` event in its **Events** view.

The same sequence runs in CI on Linux and macOS against the built wheel:
`task package:smoke` ([scripts/smoke_install.py](../../scripts/smoke_install.py)).

## Real runs

```bash
hc --version                             # the prerequisite
swarmh daemon start --web-port 0         # default session adapter is hc
swarmh doctor --surface codex            # optional: verify live MCP tool discovery
swarmh new "fix the flaky test in tests/test_io.py" --run-id run_demo
swarmh start run_demo                    # default: 3x opencode (openrouter/~deepseek/deepseek-flash-latest)
swarmh web --run run_demo                # or: swarmh tui run_demo
```

`swarmh start` proposes and approves the objective + configuration over the control API, spawns
each agent in `hc` inside the run's working directory, injects per-agent `SWARMH_AUTH_FILE` /
`SWARMH_TOKEN` credentials, and wires the run-scoped MCP surface (`swarmh-mcp` + `swarmh_brief`
+ any configured tool packs) automatically for Tier A harnesses (`codex`, `agy`, `claude`,
`opencode`).

Customize count, harnesses, models, and tool packs via `--count`, `--harness`, `--model`,
`--agent`, `--agents-json`, or a JSON/YAML `--config` file. See [minimum-run.md](minimum-run.md)
for tested command and config examples, and
[mcp-and-tool-packs.md](../guides/mcp-and-tool-packs.md) for MCP & `pack.yaml` details.

To stop all sessions and close a run cleanly:

```bash
swarmh run.terminate --run run_demo --outcome accepted --reason "done"
```

The web cockpit does all of this without the CLI: its **New run** form replaces `swarmh new` +
`swarmh start` (same options, same config files), and a running run has **Pause** / **Resume** /
**Stop run…** buttons. See [minimum-run.md](minimum-run.md#the-same-from-the-browser).

Approval mode defaults to `supervised`: structural changes wait as pending approvals (web:
**Overview** view, Approve / Deny; TUI: `a` / `d`; CLI: `swarmh approvals`, `approval.grant`).

## The web cockpit

- `swarmh web` starts `swarmhd` with its loopback web endpoint if it is not running, then prints
  and opens `http://127.0.0.1:PORT/#token=…`. `--port N` fixes the port; `--no-open` only
  prints the URL; `--run R` opens a run directly, otherwise the page opens on the **New run**
  form with every run of this state directory in the sidebar.
- A run opens as a tab with the views Overview (approvals, objective, budget), Results
  (candidates, decisions, evaluations, final report), Control plane (dimensions, phases, policy
  rules), Blackboard, Events (full payloads, foldable), Agents and Commands (any primitive).
  The replay scrubber shows all of them as of any event.
- The endpoint binds `127.0.0.1` only and refuses other origins and host names. The token is in
  the URL *fragment*, which the browser never sends to a server; the page keeps it for that tab
  only. Treat the printed URL like a password.
- If `swarmhd` is already running without the endpoint, `swarmh web` says so: run
  `swarmh daemon stop && swarmh web`, or start `swarmhd` with `swarmh daemon start --web-port 0`
  (or `SWARMH_WEB_PORT=0`).

## Where things live

`$SWARMH_STATE_DIR` (default `./.swarmh`):

| Path | What |
| --- | --- |
| `swarmhd.sock` | the control socket (mode 0600, directory 0700) |
| `tokens/user.token`, `tokens/operator.token` | client tokens (0600) |
| `tokens/agents/<agent-id>.token` | one token per participant, bound to `swarm_agent:<agent-id>` (0600) |
| `packs/<pack-id>/pack.yaml` | user-installed tool packs (`swarmh pack add`) |
| `runs/<run-id>/agents/<agent-id>/surface/` | ephemeral run-scoped MCP & guidance files (deleted on agent teardown) |
| `workspaces/` | per-run git forests, when a run uses the git workspace |
| `web.json` | the web endpoint's URL and port while it is up (no secret) |
| `store/` | the event store (SQLite + `events.jsonl`), the source of truth |

Global learning & config homes (shared across all local projects on the machine):

| Path | What |
| --- | --- |
| `~/.local/share/swarmh/ledger.db` | cross-repo derived run ledger v2 (override with `--learning-home` / `SWARMH_LEARNING_HOME` / `XDG_DATA_HOME`) |
| `~/.config/swarmh/config.json` | non-secret user preferences such as `neon.enabled` (`0600`) |
| `~/.config/swarmh/.env` | optional user-level secrets auto-loaded by `swarmhd` (e.g. `SWARMH_NEON_DATABASE_URL`, `0600`) |

See [project-and-telemetry-setup.md](../guides/project-and-telemetry-setup.md) for setting up a
new project and enabling multi-machine Neon telemetry.

## Upgrade and uninstall

```bash
swarmh daemon stop
uv tool install --force --reinstall "git+https://github.com/alberthupa/swarm_harness"
uv tool uninstall swarmh                 # or: pipx uninstall swarmh
```

Removing the state directory deletes run history; keep it if you want replay and the ledger.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `'hc' not found on PATH` | Install `hc`, or try with `--session fake`. |
| `swarmhd did not come up` | Run `swarmh daemon start --foreground` to see its output. |
| `permission denied … sandbox may be blocking Unix domain sockets` | The agent's shell sandbox blocked `swarmhd.sock` (`EPERM`); use Tier A MCP tools (`swarmh-mcp`) or launch with `--permission-profile full_access`. |
| `AF_UNIX path too long` | Use a shorter `SWARMH_STATE_DIR` (macOS limits socket paths to ~104 bytes). |
| A run still shows `running` after a reboot | Restart `swarmhd`: a run none of whose agent sessions survived is ended as `aborted`. Otherwise stop it with **Stop run…** or `swarmh run.terminate --outcome aborted`. |
| Web page says *reconnecting…* | `swarmhd` stopped; restart it, the page resumes where it left off. |
| Web page asks for a token | Open the URL printed by `swarmh web`, or paste `tokens/user.token`. |

### Local rebuild & reinstall

```bash
cd /path/to/swarm_harness
rm -rf dist && uv build --out-dir dist
uv tool install --force dist/swarmh-*.whl

cd /path/to/your-run-dir
swarmh daemon stop
swarmh daemon start --web-port 0
swarmh web
```
