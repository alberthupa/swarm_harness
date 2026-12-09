# Credentials

Swarm Harness does not hold model or vendor credentials (arch §18.2). This page lists every
secret it touches, where each lives, and what it never does.

## What Swarm Harness never does

- It never asks for, stores, or forwards API keys, OAuth tokens or passwords of agent
  harnesses (`claude`, `codex`, `opencode`, `pi`, `agy`).
- It never writes a vendor credential into the event log, the ledger, run bundles or exports.
- It never sends anything off your machine by itself. Model traffic is the harnesses' own.

## Agent harnesses: their own login

`hc` spawns each harness inside your authenticated login environment, so every harness uses
its **native** credential store: its keyring entry, its config-directory login, or the
environment variables its vendor documents. Log in to each harness the normal way *before*
adding it to a swarm:

```bash
claude      # follow its login flow once
codex login
# … and so on for the harnesses you use
```

Preflight health checks (`health.check`) check that the credential environment variables a
harness descriptor requires are present, then run a short probe session through `hc` and verify
its answer; a harness that is not logged in fails the probe and the cockpit shows why. They
never try to fix a login for you.

## LLM-judge evaluators

v0.1 ships the LLM-judge evaluator as a stub (`adapters/evaluator_llm`); the evaluators in use
are the shell/test and document-rules evaluators, which need no credentials. When the judge
lands it will follow arch §18.2: reuse the **standard provider environment variables** (for
example `ANTHROPIC_API_KEY`) of the process that runs swarmd, or a clean single-shot harness
invocation, read at call time and never recorded.

## swarmd's own tokens

These are the only secrets Swarm Harness creates. They authenticate *clients to your local
swarmd*, not you to any vendor.

| File | Actor | Used by |
| --- | --- | --- |
| `$SWARM_STATE_DIR/tokens/user.token` | `user` | `swarm`, `swarm tui`, `swarm web` |
| `$SWARM_STATE_DIR/tokens/operator.token` | `operator` | `swarm operator`, the operator MCP server |
| `$SWARM_STATE_DIR/tokens/agents/<agent-id>.token` | `swarm_agent:<agent-id>` | the agent's own `swarm` calls; swarmd creates it at spawn and passes its path as `SWARM_AUTH_FILE` / `SWARM_TOKEN` |

- Created on first start with 32 random bytes, file mode `0600`, directory `0700`.
- swarmd derives the actor from the token (`session.hello`); a client can never claim an
  actor in an envelope (arch §8.1).
- **Rotate:** stop swarmd, delete the token file, start swarmd. A new token is created; old
  cockpits must reconnect with the new one.
- **Web cockpit:** `swarm web` puts the user token in the URL fragment
  (`#token=…`). Fragments are not sent to servers and the page removes it from the address
  bar, keeping it in tab-scoped `sessionStorage`. Do not paste that URL into chats or tickets.

## Harness trust entries

Some harnesses keep a list of trusted workspaces (for example Antigravity). Swarm Harness
manages the entries it adds through an advisory-locked, reference-counted journal reconciled
on every swarmd start, so a crashed run never leaves a dangling trust entry
([ADR 0005](../adr/0005-session-port-hc-framing-and-codex-driver.md)).

## Remote runs

The web endpoint binds `127.0.0.1` only. To reach a runtime on another machine, use an
authenticated tunnel you control (for example SSH port forwarding:
`ssh -L 8765:127.0.0.1:8765 host`) and start swarmd there with `--web-port 8765`. Do not
expose the port directly.
