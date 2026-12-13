"""Pure cockpit renderer: view model -> fixed-size text frame (M8-T3).

No terminal I/O here, so frames are snapshot-testable; `app.py` paints them with curses.
"""

from __future__ import annotations

from typing import Any

from swarmh.clients.tui.view_model import CockpitViewModel

HELP_LINE = (
    " : palette  a approve  d deny  j jump-in  tab agent  [ ] { } replay  l live  r refresh  q quit"
)


def _fit(text: str, width: int) -> str:
    text = text.replace("\n", " ")
    return text[:width].ljust(width) if width > 0 else ""


def _title(label: str, width: int) -> str:
    return _fit(f"─ {label} " + "─" * width, width)


def _columns(left: list[str], right: list[str], width: int) -> list[str]:
    half = (width - 1) // 2
    rows = max(len(left), len(right))
    left = left + [""] * (rows - len(left))
    right = right + [""] * (rows - len(right))
    return [_fit(_fit(a, half) + "│" + b, width) for a, b in zip(left, right, strict=True)]


def _num(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.2f}".rstrip("0").rstrip(".")
    return str(value)


def _roster(vm: CockpitViewModel, rows: int) -> list[str]:
    agents = vm.agents()
    lines = [f" ROSTER ({len(agents)})"]
    if not agents:
        return [*lines, "  (no agents)"]
    selected = vm.selected()
    for agent in agents[:rows]:
        marker = ">" if selected is not None and agent is not None and agent == selected else " "
        model = "/".join(str(x) for x in (agent.get("harness"), agent.get("model")) if x)
        lines.append(
            f" {marker} {agent.get('agent_id', '?'):<10} {model:<18} "
            f"{agent.get('status', '?'):<9} {agent.get('health') or ''}"
        )
    return lines


def _approvals(vm: CockpitViewModel, rows: int) -> list[str]:
    pending = vm.pending_approvals()
    policy = vm.control_policy()
    lines = [f" APPROVALS ({len(pending)})  policy={policy or 'manual'}"]
    if not pending:
        hint = "  (none pending)" if policy else "  (none pending — manual control)"
        return [*lines, hint]
    for cid, record in pending[:rows]:
        actor = record.get("actor") or {}
        lines.append(f"  {cid} {record.get('primitive')} by {actor.get('kind')}:{actor.get('id')}")
    return lines


def _evaluations(vm: CockpitViewModel, rows: int) -> list[str]:
    results = vm.evaluations()
    lines = [f" EVALUATION ({len(results)})"]
    if not results:
        return [*lines, "  (no results yet)"]
    for result in results[-rows:]:
        verdict = result.get("constraints_satisfied")
        score = result.get("score")
        lines.append(
            f"  {result.get('eval_id')} {result.get('category')} "
            f"ok={_num(verdict)} score={_num(score)} by {result.get('evaluator_id') or '?'}"
        )
    return lines


def _budget(vm: CockpitViewModel) -> list[str]:
    b = vm.budget()
    return [
        " BUDGET",
        f"  tokens {_num(b.get('used_total_tokens'))} / {_num(b.get('max_tokens'))}",
        f"  cost   ${_num(b.get('used_cost_usd'))} / ${_num(b.get('max_cost_usd'))}",
        f"  turns  {_num(b.get('used_turns'))} / {_num(b.get('max_turns'))}",
    ]


def render(
    vm: CockpitViewModel, width: int, height: int, *, prompt: str | None = None
) -> list[str]:
    """Render exactly `height` lines of exactly `width` characters."""
    rs = vm.run_state
    phase = vm.phase()
    objective = vm.objective()
    link = "connected" if vm.connected else "RECONNECTING"
    seq = f"seq:{vm.last_seq}" if vm.scrub_seq is None else f"REPLAY {vm.scrub_seq}/{vm.last_seq}"
    header = (
        f" SWARM {vm.run_id}  status:{rs.get('status', '?')}  "
        f"mode:{rs.get('approval_mode', '?')}  phase:{phase['phase_id'] or '-'}  "
        f"{seq}  [{link}]"
    )
    lines = [_fit(header, width), _title("objective", width)]
    lines.append(_fit(f" r{objective.get('revision', 0)}: {objective.get('statement', '')}", width))
    locks = ",".join(phase["locks"]) or "none"
    lines.append(
        _fit(
            f" PHASE topology={phase['topology'] or '-'}  interaction={phase['interaction'] or '-'}"
            f"  decision={phase['decision'] or '-'}  locks={locks}",
            width,
        )
    )
    counts = vm.shared_counts()
    lines.append(
        _fit(
            f" WORK  posts={counts['posts']}  hypotheses={counts['hypotheses']}"
            f"  candidates={counts['candidates']}  policy={phase['policy'] or 'manual'}",
            width,
        )
    )
    lines.append(_title("swarm", width))
    lines += _columns(_roster(vm, 6), _approvals(vm, 6), width)
    lines += _columns(_evaluations(vm, 3), _budget(vm), width)
    lines.append(_title("events", width))

    help_line = (
        " :start [--config FILE] [--bypass-permissions]  : palette  q quit"
        if rs.get("status") == "draft"
        else HELP_LINE
    )
    footer = [_fit(prompt if prompt is not None else (vm.message or help_line), width)]
    feed_rows = max(0, height - len(lines) - len(footer))
    feed = list(vm.feed)[-feed_rows:] if feed_rows else []
    for item in feed:
        mark = ">" if vm.scrub_seq is not None and item.seq == vm.scrub_seq else " "
        lines.append(
            _fit(f"{mark}{item.seq:>5} {item.type:<26} {item.actor:<22} {item.summary}", width)
        )
    lines += [_fit("", width)] * (feed_rows - len(feed))
    if height <= 0:
        return []
    # The footer (palette prompt / status) always stays visible; the body is cut instead.
    return [*lines[: height - len(footer)], *footer][-height:]


__all__ = ["HELP_LINE", "render"]
