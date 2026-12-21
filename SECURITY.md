# Security Policy

## Supported Versions

During the `0.x` release series, security fixes are applied to the latest minor/patch release on `main`.

## Reporting a Vulnerability

Please **do not** report security vulnerabilities through public GitHub issues.

Instead, use [GitHub Private Vulnerability Reporting](https://github.com/alberthupa/swarm_harness/security/advisories/new) on this repository. Include:

- A description of the vulnerability and affected component(s)
- Steps to reproduce or a proof-of-concept
- Potential impact and any suggested mitigation

You can expect an acknowledgment within 5 business days and coordinated disclosure once a fix is ready.

## Security Model Overview

Swarm Harness is designed as a **local-first** outer-loop runtime:

- **Loopback-only control planes:** `swarmhd` listens on a mode-`0600` Unix domain socket inside a mode-`0700` state directory, and optionally on IPv4 loopback (`127.0.0.1`) with strict `Host` and `Origin` checks, CSP headers (`default-src 'none'`), and `frame-ancestors 'none'`.
- **Token-bound authority:** Every client (`user`, `operator`, `swarm_agent`) authenticates via `session.hello` using a `0600` token file; the daemon derives the actor exclusively from the authenticated session, never from client-supplied payloads.
- **No credential storage:** Swarm Harness never stores or proxies model API keys; individual agent harnesses (`claude`, `codex`, `agy`, `opencode`, `pi`) authenticate natively.
- **Clean-room evaluation:** The deterministic verifier evaluates artifacts against pinned snapshots with path allowlists/protected-path restoration and optional network isolation.
