# Install & first run

How to install Swarm Harness v0.x as a user, check that it works, and open the cockpit. For
contributor setup (`task check`, pre-commit) see [dev.md](dev.md). Credentials are covered in
[credentials.md](credentials.md).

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
   terminal session. Swarm Harness starts and steers agents only through `hc`; it is a
   prerequisite, not a Python dependency. Install it by following `hc`'s own instructions and
   check `hc --version` is on your `PATH`.
4. **For real runs only: the agent harness CLIs you want in a swarm** (`claude`, `codex`,
   `opencode`, `pi`, `agy`), each installed and logged in the way its vendor documents. Swarm
   Harness never asks for their credentials (see [credentials.md](credentials.md)).
5. **`git`** if runs use the git workspace (worktrees per agent).

You can try everything below without `hc` or any harness: `--session fake` runs swarmd on a
deterministic in-process fake.

## Install

From a release (replace the version with the one you want):

```bash
uv tool install https://github.com/alberthupa/swarm_harness/releases/download/v0.1.0/swarm_harness-0.1.0-py3-none-any.whl
# or
pipx install https://github.com/alberthupa/swarm_harness/releases/download/v0.1.0/swarm_harness-0.1.0-py3-none-any.whl
```

From a git tag:

```bash
uv tool install "git+https://github.com/alberthupa/swarm_harness@v0.1.0"
```

Optional analytics extra (Parquet exports of the run ledger):

```bash
uv tool install "swarm-harness[analytics] @ git+https://github.com/alberthupa/swarm_harness@v0.1.0"
```

This puts two commands on your `PATH`: `swarm` (the client) and `swarmd` (the daemon; the
client starts it for you).

## Verify (no harness needed)

```bash
export SWARM_STATE_DIR=~/.swarm-try     # where swarmd keeps its socket, tokens, store
swarm --session fake daemon start --web-port 0
swarm new "try swarm harness" --run-id run_try
swarm runs
swarm web --run run_try                 # opens the web cockpit on that run (no --run: the New run form)
swarm tui run_try                       # or the terminal cockpit (q to quit)
swarm daemon stop
```

Expected: `daemon start` prints `swarmd started (…/swarmd.sock)`, `new` prints the run id and
`accepted`, `runs` lists `run_try`, and the web cockpit shows the run as a draft with a
`run.created` event in its **Events** view.

The same sequence runs in CI on Linux and macOS against the built wheel:
`task package:smoke` ([scripts/smoke_install.py](../../scripts/smoke_install.py)).

## Real runs

```bash
hc --version                            # the prerequisite
swarm daemon start --web-port 0         # default session adapter is hc
swarm new "fix the flaky test in tests/test_io.py" --run-id run_demo
swarm start run_demo                    # default: 3x opencode (openrouter/~deepseek/deepseek-flash-latest)
swarm web --run run_demo                # or: swarm tui run_demo
```

`swarm start` proposes and approves the objective + swarm configuration over the control API,
spawns each agent in `hc` inside the run's working directory, and injects per-agent
`SWARM_AUTH_FILE` / `SWARM_TOKEN` credentials so agents can post progress, hypotheses, and
candidates directly via `swarm`.

Customize count, harnesses, and models via `--count`, `--harness`, `--model`, `--agent`,
`--agents-json`, or a JSON/YAML `--config` file. See [minimum-run.md](minimum-run.md) for the
tested 3× OpenCode DeepSeek command and config examples, and
[docs/plans/real-agent-runtime.md](../plans/real-agent-runtime.md) for the real-agent runtime
aim and verification checklist.

To stop all sessions and close a run cleanly:

```bash
swarm run.terminate --run run_demo --outcome accepted --reason "done"
```

The web cockpit does all of this without the CLI: its **New run** form replaces `swarm new` +
`swarm start` (same options, same config files), and a running run has **Pause** / **Resume** /
**Stop run…** buttons. See [minimum-run.md](minimum-run.md#the-same-from-the-browser).

Approval mode defaults to `supervised`: structural changes wait as pending approvals (web:
**Overview** view, Approve / Deny; TUI: `a` / `d`; CLI: `swarm approvals`, `approval.grant`).

## The web cockpit

- `swarm web` starts swarmd with its loopback web endpoint if it is not running, then prints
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
- If swarmd is already running without the endpoint, `swarm web` says so: run
  `swarm daemon stop && swarm web`, or start swarmd with `swarm daemon start --web-port 0`
  (or `SWARM_WEB_PORT=0`).

## Where things live

`$SWARM_STATE_DIR` (default `./.swarm`):

| Path | What |
| --- | --- |
| `swarmd.sock` | the control socket (mode 0600, directory 0700) |
| `tokens/user.token`, `tokens/operator.token` | client tokens (0600) |
| `tokens/agents/<agent-id>.token` | one token per swarm agent, bound to `swarm_agent:<agent-id>` (0600) |
| `workspaces/` | per-run git forests, when a run uses the git workspace |
| `web.json` | the web endpoint's URL and port while it is up (no secret) |
| `store/` | the event store (SQLite + `events.jsonl`), the source of truth |
| `ledger.db` | the derived run ledger (rebuildable: `swarm ledger rebuild`) |

## Upgrade and uninstall

```bash
swarm daemon stop
uv tool upgrade swarm-harness           # or: uv tool install --force <new wheel/tag>
uv tool uninstall swarm-harness         # or: pipx uninstall swarm-harness
```

Removing the state directory deletes run history; keep it if you want replay and the ledger.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `'hc' not found on PATH` | Install `hc`, or try with `--session fake`. |
| `swarmd did not come up` | Run `swarm daemon start --foreground` to see its output. |
| `AF_UNIX path too long` | Use a shorter `SWARM_STATE_DIR` (macOS limits socket paths to ~104 bytes). |
| A run still shows `running` after a reboot | Restart swarmd: a run none of whose agent sessions survived is ended as `aborted`. Otherwise stop it with **Stop run…** or `swarm run.terminate --outcome aborted`. |
| Web page says *reconnecting…* | swarmd stopped; restart it, the page resumes where it left off. |
| Web page asks for a token | Open the URL printed by `swarm web`, or paste `tokens/user.token`. |
