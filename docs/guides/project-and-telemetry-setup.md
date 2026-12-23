# Project Setup, Global Telemetry & Multi-Machine Workflow

This guide covers installing or reinstalling `swarmh` from GitHub on any machine, setting up a
new local project, and enabling global cross-machine telemetry via Neon Serverless Postgres.

---

## 1. Install or Reinstall `swarmh` from GitHub

Install the CLI (`swarmh`), daemon (`swarmhd`), and agent MCP bridge (`swarmh-mcp`) directly
from GitHub with [`uv`](https://docs.astral.sh/uv/):

```bash
uv tool install "git+https://github.com/alberthupa/swarm_harness"
```

Include optional Parquet export support (`pyarrow`):

```bash
uv tool install "swarmh[analytics] @ git+https://github.com/alberthupa/swarm_harness"
```

### Reinstall / Update to Latest `main` on Any Machine

Stop any running local daemon in your active project first, then force-reinstall from GitHub:

```bash
swarmh daemon stop 2>/dev/null || true
uv tool install --force --reinstall "git+https://github.com/alberthupa/swarm_harness"
```

Verify the installed version and commands:

```bash
swarmh --help
swarmh telemetry --help
```

> **Local clone / contributor installs:** build and install a **non-editable wheel** rather
> than `-e` so sandboxed agents (`codex`, `agy`) never hit `ModuleNotFoundError` when running
> `swarmh-mcp` outside the `swarm_harness` repo directory:
> ```bash
> cd ~/Projects/swarm_harness
> rm -rf dist && uv build --out-dir dist
> uv tool install --force dist/swarmh-*.whl
> ```

---

## 2. Set Up a New Local Project

Every repository gets its own lightweight local `.swarmh/` directory for sockets, tokens, event
logs, and git worktrees, while **automatically sharing** the machine's global learning ledger
(`~/.local/share/swarmh/ledger.db`) across all projects.

```bash
cd /path/to/your-project

# 1. Start the project-local daemon (with web cockpit enabled on a free localhost port)
swarmh daemon start --web-port 0

# 2. (Optional) Verify harness + MCP surface wiring
swarmh doctor --surface codex
swarmh doctor --surface agy

# 3. Create and start a run
swarmh new "Fix the flaky parser test and keep public API intact" --run-id run_01
swarmh start run_01

# 4. Observe live in browser or terminal
swarmh web --run run_01
# or: swarmh tui run_01
```

Make sure `.swarmh/` is in your project's `.gitignore` (or global gitignore) so local runtime
sockets, tokens, and SQLite files are never committed.

### Where State Lives

| Scope | Default Path | Override Env / Flag | Contents |
| --- | --- | --- | --- |
| **Project-local** | `./.swarmh/` | `--state-dir` / `SWARMH_STATE_DIR` | `swarmhd.sock`, `tokens/`, `store/` (`events.jsonl` + SQLite), `workspaces/`, `web.json` |
| **Global learning home** | `~/.local/share/swarmh/` | `--learning-home` / `SWARMH_LEARNING_HOME` / `XDG_DATA_HOME` | Cross-repo `ledger.db` (v2), `genomes/`, `bundles/`, `suites/` |
| **Global user config** | `~/.config/swarmh/config.json` | `SWARMH_CONFIG_HOME` / `XDG_CONFIG_HOME` | Non-secret user switches (e.g. `neon.enabled`, `batch_size`, `instance_label`) |
| **Global secrets dotenv** | `~/.config/swarmh/.env` | `SWARMH_ENV_FILE` | Secret environment variables auto-loaded by `swarmhd` (e.g. `SWARMH_NEON_DATABASE_URL`) |

---

## 3. Enable Global Cloud Telemetry (Neon Serverless Postgres)

Neon telemetry is **opt-in and off by default** (zero outbound network calls when off). When
enabled, every `swarmhd` instance on every machine streams committed run events, 5D run
summaries, RSI genomes, and RSI verdicts post-commit over stdlib HTTPS `/sql` to one shared
Neon database.

### Step A — Create a Neon Project (Once)

1. Create a free Neon project at [console.neon.tech](https://console.neon.tech) (keep defaults:
   `main` branch, `neondb` database, scale-to-zero enabled).
2. **Do not create tables manually.** `swarmhd` automatically runs idempotent
   `CREATE TABLE IF NOT EXISTS` DDL for `swarmh_instances`, `swarmh_runs`, `swarmh_events`,
   `swarmh_rsi_genomes`, and `swarmh_rsi_verdicts` on first sync.
3. Copy the connection string from **Connect → Connection string**:
   `postgresql://<user>:<password>@<ep-xxxx.region.aws.neon.tech>/neondb?sslmode=require`

### Step B — Save the Connection String in `~/.config/swarmh/.env` (Per Machine)

`swarmhd` automatically loads `~/.config/swarmh/.env` whenever `SWARMH_NEON_DATABASE_URL` is
not already exported in your shell (shell environment variables always take precedence). Secrets
are never written to `~/.config/swarmh/config.json`, `ledger.db`, or `telemetry.status` output.

```bash
mkdir -p ~/.config/swarmh
cat <<'EOF' > ~/.config/swarmh/.env
SWARMH_NEON_DATABASE_URL="postgresql://neondb_owner:...@ep-....aws.neon.tech/neondb?sslmode=require"
EOF
chmod 600 ~/.config/swarmh/.env
```

### Step C — Enable & Verify Telemetry (Per Machine)

From any project directory (or with a temporary state dir):

```bash
swarmh telemetry enable --instance-label "$(hostname)"
swarmh telemetry flush
swarmh telemetry status
```

Expected output:

```text
telemetry sync: enabled (sink=neon, configured=True)
  instance=inst:... host=<your-hostname>
  synced: events=... runs=... genomes=... verdicts=... pending_runs=0
```

Because `telemetry enable` persists `neon.enabled = true` into `~/.config/swarmh/config.json`,
**every future local project on that machine** will automatically sync to Neon without any
per-project configuration.

### Toggling Off or Overriding Per Daemon

```bash
# Disable globally on this machine (zero outbound sockets/HTTP calls)
swarmh telemetry disable

# Override for a single daemon session without changing config.json
swarmh daemon start --neon-sync off
# or via env:
SWARMH_NEON_SYNC=off swarmhd --state-dir .swarmh
```

### Outage Resilience

Sync runs asynchronously post-commit using durable per-run cursors in
`ledger.db` (`telemetry_sync_cursors`). If your laptop is offline or Neon returns HTTP `503`,
local runs continue unaffected with zero latency impact; once connectivity returns, pending
events `1..last_seq` and 5D summaries replay automatically in exact order (or immediately via
`swarmh telemetry flush`).
