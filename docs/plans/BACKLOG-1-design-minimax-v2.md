# Design (minimax, run 2): the agent surface as *data* — tool packs + a 3-slot harness profile + a pulled phase contract

> BACKLOG §1. Answers the owner's three questions directly:
> 1. elegant? 2. cheap for a *new* harness? 3. easy to change the insides (Apify) while users
> install/upgrade the swarm executables from git?
>
> Companion to `BACKLOG-1-synthesis.md` / `-ds` / `-qwen`: the layered shape (registry
> projection → one stdio bridge → daemon-owned guidance → per-driver binding) is agreed.
> This document adds the parts I believe are still under-specified, each verified against the
> tree and against the **actual `--help` output of the five harness CLIs on this machine**:
>
> * **A. Packs are manifests, not code** (three resolution roots; code is optional).
> * **B. A harness is a 3-slot *profile* rendered by one shared renderer**, not a new renderer
>   per driver — with an explicit tier ladder so an unknown harness still works.
> * **C. The phase contract is *pulled*, not pushed**: `agent.brief` (gateway extension) →
>   MCP `initialize.instructions` + a `swarm_brief` tool. This is what actually kills the
>   "cheap model obeys the aim literally and skips the protocol" bug.
> * **D. Nothing is ever stale after an upgrade**, because the bridge command is resolved at
>   spawn from the *daemon's own* installation and every injected file is run-scoped.

---

## 0. The one idea

> **Swarm never tells an agent *in prose* how to take part. It gives the agent (1) tools, and
> (2) one tool whose answer is "what the protocol expects from you right now". The prompt
> carries only identity and the user's pure objective.**

Everything else follows from keeping the three roles apart:

| Role | Owner | Question | Where it lives |
| --- | --- | --- | --- |
| **Projection** (what an agent may *see*) | bus/authority | which primitives does the guard allow this actor? | new `CommandBus.authorize_spec` → `tools_for` (per ds's audit: build a synthetic `Envelope`, call the *same* `AuthorityGuard.authorize`; never a parallel predicate) |
| **Selection** (what this run *needs*) | **tool packs** (data) | which servers + guidance docs are in this run? | `pack.yaml` manifests: bundled assets → `$SWARM_STATE_DIR/packs/` → run config |
| **Rendering** (how *this* harness receives it) | driver | flags / env / files | declarative `SurfaceProfile` (3 slots) + one shared `SurfaceRenderer` |

---

## A. Tool packs = data, three roots, code optional

A pack is a directory (or an inline block in `swarm.yaml`) with one manifest:

```yaml
# pack.yaml — the whole contract; no Python required
id: apify
version: 1
description: Apify Actors (web scraping) as agent tools.
mcp_servers:                       # any number; swarm's own server is just another entry
  apify:
    command: npx
    args: ["-y", "@apify/actors-mcp-server"]
    env:
      APIFY_TOKEN: { from_env: APIFY_TOKEN }     # reference, never a literal
guidance:                          # optional markdown, merged into the run's guidance bundle
  - file: guidance/apify.md
requires:
  env: [APIFY_TOKEN]               # preflight: missing → run log warning, pack skipped
```

Resolution roots, highest precedence first:

1. **run config** (`swarm.yaml` → `tools: {apify: {...}}`) — inline, no install at all;
2. **state dir** `$SWARM_STATE_DIR/packs/<id>/` — `swarm pack add <git-url|path>` copies/links a
   pack; a user can add Apify **without upgrading swarm**;
3. **bundled** `src/swarm_harness/assets/packs/<id>/` — shipped in the wheel (`hatch`
   force-include, same mechanism as `primitives.yaml`), so `uv tool upgrade` delivers new packs.

**Swarm's own participant surface is the built-in pack `swarm-participant`**, whose server is
`swarm-mcp`. Consequences:

* there is exactly *one* code path for "a server an agent gets", so Apify and swarm are wired
  identically — no special case in any driver;
* packs that need real logic (not just an external MCP server) may add
  `[project.entry-points."swarm_harness.tool_packs"]`, discovered by the bridge at start. The
  manifest stays the default; code is the escape hatch. (This keeps ds's "packs are entry
  points" property while making the common case — an external MCP server + a doc — pure data.)

**Secrets:** `env` values are *references* (`from_env`, `from_file`); the daemon resolves them at
spawn, passes them to the child, and records only **key names** in `resolved_settings`
(`env_keys` already exists) — never values in argv, events, or the event log.

---

## B. A harness is a 3-slot profile + one shared renderer

The neutral input, built once by the daemon for every agent (domain type, no harness names):

```python
@dataclass(frozen=True)
class AgentSurface:                 # core/domain
    servers: Mapping[str, McpServerSpec]   # name -> {command, args, env} | {url, headers}
    guidance: tuple[GuidanceDoc, ...]      # ordered markdown docs (packs + participant skill)
    identity: AgentIdentity                # run_id, agent_id, peers, cwd
    task: str                              # the user's PURE objective
```

Each driver declares a **profile** (data) instead of bespoke wiring code:

```python
SurfaceProfile(
    mcp=Slot(kind="flags", template=("--mcp-config", "{mcp_json}", "--strict-mcp-config")),  # claude
    guidance=Slot(kind="mcp_instructions", fallback=("--append-system-prompt-file", "{guidance_file}")),
    task=Slot(kind="positional"),
)
```

`SurfaceRenderer.render(profile, surface) -> RenderedSurface(argv_extra, env_extra, files)` is
**one shared component** (in `adapters/`, imported by every driver). It materializes files under
`$SWARM_STATE_DIR/runs/<run_id>/agents/<agent_id>/surface/` and returns paths; drivers only add
their own model/effort/permission flags. Verified per-harness rows (from the CLIs installed on
this machine, 2026-12-12):

| Harness | MCP slot (verified) | Guidance slot | Notes |
| --- | --- | --- | --- |
| **claude** | `--mcp-config <json> --strict-mcp-config` (`--mcp-config <configs...>`; `--strict-mcp-config` = "only use MCP servers from --mcp-config") | `initialize.instructions` → fallback `--append-system-prompt[-file]`; skills via `--plugin-dir`/`.claude/skills` | session-scoped, user config untouched |
| **codex** | `-c mcp_servers.<name>.command/args/env=...` (already rendered at `harness_codex/driver.py:222`); migrate to a generated `config.toml` under a run-scoped `CODEX_HOME` when `-c` is dropped | `instructions` → fallback `-c developer_instructions=` | driver already manages `CODEX_HOME` + a trust journal |
| **agy** | `--settings <json|file>` — *"Settings for this session only, never saved"*; `agy mcp` manages the persistent variant | `instructions` → fallback prompt/`--add-dir` doc | cleanest session-scoped injection of all five |
| **opencode** | `opencode.json` (`mcp` block) via run-scoped config file (`OPENCODE_CONFIG`) or `--config`; `opencode mcp` is the persistent variant | `instructions` → `instructions` key in config / run-scoped skill dir | driver passes `--prompt`; `--mini` keeps TUI light |
| **pi** | **none** (`pi --help` has no MCP; extensions via `-e`) | `--skill <path>` + `--append-system-prompt <text|file>` (both verified) | Tier B: guidance file + `swarm` CLI |
| *unknown* | none | prompt fallback | Tier C: today's behaviour, zero integration cost |

**Tier ladder** (the profile declares the highest tier it can do; the renderer degrades):

* **Tier A — MCP**: typed tools + `instructions` + `swarm_brief`.
* **Tier B — skill file + CLI**: guidance markdown delivered through the harness's file/skill
  mechanism; tools = the existing `swarm` CLI, but the *bundle* (not the aim) names the commands.
* **Tier C — prompt**: today's inline text (kept for unknown harnesses).

So "add a harness" = capability row + a `SurfaceProfile` (~10–20 lines) + one contract test that
renders it. Nothing above the renderer changes.

**Two hard rules** (both are cheap to test):
1. assert on **rendered argv/env/files**, never on `supports.mcp_tools` (today it is `True` for
   four drivers that ignore `mcp_config` — `mcp_enabled` is a lie);
2. **never write into the user's repo or user-global harness config** — everything is run-scoped
   under the state dir, removed on `teardown_trust`.

---

## C. The phase contract is pulled, not pushed (`agent.brief`)

The real bug in §1 is not "the prompt mentions a command" — it is that **the obligations live in
prose that a cheap model can ignore**, and that the obligations *change mid-run* while the
prompt cannot. Interaction plugins already own the text (`directive_for_run`, `AgentDirective`).
Add a **read-only gateway extension** next to `ledger.*`:

```python
# core/daemon (ExtensionMethod, user_only=False, read-only — never touches the bus write path)
"agent.brief": {run_id, agent_id} -> {
    "phase": "peer_review", "protocol": "peer_review",
    "required_outputs": ["candidate_approve | candidate_object on revision N"],
    "text": "<the plugin's own directive, rendered without shell verbs>",
    "peers": [...], "deadline": ...
}
```

The bridge serves it three ways, all from the same call:

1. **`initialize.instructions`** — static participant contract + the current brief. Every MCP
   client shows this to the model as server instructions.
2. **`swarm_brief` tool** — "What does the swarm expect from me right now?" Returns the live
   brief. Cheap models that ignore prose still call tools; a stalled agent can re-read it.
3. *(optional)* MCP **resource** `swarm://run/<id>/brief` for harnesses that surface resources.

The existing `AgentDirective` push stays as the **nudge** channel: on a phase change it becomes a
two-line "phase changed → call `swarm_brief`" (Tier A) or the full directive text (Tiers B/C).
One owner (the plugin), two renderings.

Result for `sdk/run_config.py`:

```python
agent_system_prompt  -> "You are swarm agent 'ds' in run 'run_x'. Peers: a, b. Cwd: /path."
agent_task_prompt    -> "<the user's objective, verbatim>"
```

and an **aim lint** in `plan_start`: if the objective contains swarm plumbing (`swarm `, `--run `,
a primitive name), warn once in the run log ("the aim mentions swarm plumbing; agents get tools +
brief instead") — never rewrite the user's text.

---

## D. Why nothing goes stale after `uv tool upgrade`

| Stored where | What | Why it cannot rot |
| --- | --- | --- |
| `primitives.yaml` (wheel) | tool catalogue | the bridge **proxies** `tools/list` live; no copy |
| bundled `assets/packs/` (wheel) | packs + participant skill | re-read at spawn; `$SWARM_STATE_DIR/packs` overrides without an upgrade |
| run-scoped `surface/` dir | mcp JSON, settings JSON, guidance files | rewritten per run, deleted on teardown; never in the user's repo |
| **nothing** | harness-global config | we never touch `~/.claude`, `~/.codex`, `~/.config/opencode` |

And the bridge command itself: `core/daemon/serve.py:_agent_spawn_env` already **prepends the
daemon's own `sys.executable` bin dir to the agent's `PATH`**, so a bare `swarm-mcp` in the
rendered MCP config resolves to *the daemon's installation* — no absolute path is baked into any
config, and after an upgrade the next spawn uses the new binary automatically. Version skew
(an agent session outliving an upgrade) is surfaced non-fatally: the bridge sends its package
version in `initialize.serverInfo`, swarmd logs a warning when it differs from its own.

---

## E. The bridge (`swarm-mcp`, ~120 lines, precedent: `clients/operator/mcp_server.py`)

* stdio JSON-RPC; identity from env (`SWARM_STATE_DIR`, `SWARM_AUTH_FILE`, `SWARM_RUN_ID`,
  `SWARM_AGENT_ID`) → `session.hello{token}` over `sdk/client.py` (clients→sdk only, per
  `.importlinter`).
* `tools/list` → live `tools_for(actor, run_id)` (authority-projected, per ds's audit) **plus**
  the bridge's own `swarm_brief`; `run_id` is **pre-bound** in the agent-facing schema so models
  never type it.
* `tools/call` → `command.submit` with the connection's actor (same validation/authority/audit
  as the CLI). World-tool packs (Apify) are executed **in the bridge process**, never routed
  through the daemon's single-writer `runtime_lock`.
* `initialize` → `instructions` (participant contract + brief) + `serverInfo.version`.
* Degrades to Tier B behaviour when the socket is unreachable: prints one line to stderr and
  exits non-zero, so the harness shows "MCP server failed" instead of silently losing tools.

---

## F. Adding Apify — end to end

*In-tree (maintainer):* add `src/swarm_harness/assets/packs/apify/{pack.yaml,guidance/apify.md}`.
No driver change, no registry change, no bridge change. Users get it on the next upgrade.

*Out-of-tree (user, no upgrade):* `swarm pack add https://github.com/…/apify-pack` (or an inline
`tools:` block in `swarm.yaml`). Same manifest, same renderer, same tiers.

*If Apify later needs swarm state* (e.g. "post the scrape result as a candidate"): that is a
**primitive** in `primitives.yaml` (`default_permissions.swarm_agent: allow`) — it then appears
as a tool on every surface automatically (CLI, MCP, cockpit) because one registry feeds them all.

---

## G. Migration order (each step mergeable, CLI path never removed)

1. `tool_name()` → `core/domain`; `CommandBus.authorize_spec` + `tools_for` (unit test: projected
   menu == guard `ALLOW` set minus `internal_only`).
2. `swarm-mcp` bridge with env-bound identity (contract test against a fake swarmd).
3. `AgentSurface` + `SurfaceProfile` + shared `SurfaceRenderer`; daemon fills it; **render test
   for every driver** (bridge argv present iff the profile says so; `pi` renders none; nothing
   written outside the state dir).
4. `agent.brief` extension + `swarm_brief` tool + `instructions`; plugins' directive text loses
   shell verbs (they already own it); `AgentDirective` becomes the nudge.
5. Packs: bundled `swarm-participant` first (dogfood), then `$SWARM_STATE_DIR/packs` + inline
   `tools:`; `swarm pack add/list`.
6. Shrink `agent_system_prompt`/`agent_task_prompt` to identity + objective; add the aim lint;
   keep Tier C text generation for unknown harnesses.
7. `swarm doctor --surface <harness>`: spawn the harness with a probe MCP server and assert the
   tool appears — the smoke test that keeps a harness row honest.

## H. Risks / open questions

* **MCP quality varies per harness** (`--mini` opencode, codex `-c` deprecation, whether a
  harness actually surfaces `instructions`). Mitigation: `swarm doctor --surface`, and the
  guidance slot's fallback is always a file/prompt — a broken MCP row degrades to Tier B.
* **`swarm_brief` could become a crutch** if its text is long. Keep it ≤ 15 lines, imperative,
  ending with the exact tool names required by the phase.
* **Pack supply chain**: a state-dir pack can point at any command. Treat packs like plugins:
  record pack id + version + command in `resolved_settings`; never run a pack's `requires.env`
  values through the event log.
* **Tier B is not optional**: `pi` has no MCP today; the CLI surface must stay first-class.
