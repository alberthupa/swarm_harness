"""The operator agent: intent -> previewed primitives -> confirmed submission (M8-T4, arch §14).

The operator has no privileged path. It connects with the operator token, so swarmd stamps
every envelope with the `operator` actor (delegation limits, `operator_denied_primitives`,
apply); it previews each translated call through `command.validate` (the daemon checks it
against the registry) and submits only after confirmation, through `command.submit` — the same
command bus every other actor uses. The preview keeps the envelope ids, so confirming twice is
an idempotent replay, not a second command.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TextIO

from swarm_harness.clients.operator.translator import (
    OperatorContext,
    ProposedCall,
    RuleTranslator,
    Translator,
)
from swarm_harness.sdk import SwarmClient
from swarm_harness.sdk.surface import RegistrySurface, load_surface, primitive_help


@dataclass(frozen=True, slots=True)
class PreviewItem:
    call: ProposedCall
    envelope: dict[str, Any]
    valid: bool
    error: str | None = None

    def describe(self) -> str:
        params = ", ".join(f"{k}={v!r}" for k, v in sorted(self.call.params.items()))
        mark = "ok " if self.valid else "BAD"
        line = f"[{mark}] {self.call.primitive}({params})"
        if self.call.mode != "command":
            line += f" as {self.call.mode}"
        return line + (f"  -- {self.error}" if self.error else "")


@dataclass
class Preview:
    preview_id: str
    run_id: str
    text: str
    items: list[PreviewItem] = field(default_factory=list)
    executed: bool = False

    @property
    def executable(self) -> list[PreviewItem]:
        return [item for item in self.items if item.valid]

    def to_dict(self) -> dict[str, Any]:
        return {
            "preview_id": self.preview_id,
            "run_id": self.run_id,
            "text": self.text,
            "items": [
                {
                    "primitive": item.call.primitive,
                    "params": item.call.params,
                    "mode": item.call.mode,
                    "valid": item.valid,
                    "error": item.error,
                    "command_id": item.envelope["command_id"],
                }
                for item in self.items
            ],
        }


class OperatorAgent:
    """Translate, preview, then (only on confirmation) submit through the bus."""

    def __init__(
        self,
        client: SwarmClient,
        *,
        translator: Translator | None = None,
        surface: RegistrySurface | None = None,
    ) -> None:
        self.client = client
        self.translator: Translator = translator if translator is not None else RuleTranslator()
        self.surface = surface if surface is not None else load_surface()
        self._ids = itertools.count(1)
        self._previews: dict[str, Preview] = {}

    def context(self, run_id: str) -> OperatorContext:
        snap = self.client.snapshot(run_id)["projections"]
        pending = sorted((snap.get("run_state") or {}).get("pending_approvals") or {})
        agents = sorted((snap.get("roster") or {}).get("agents") or {})
        return OperatorContext(
            run_id=run_id, pending_approvals=pending, agents=agents, surface=self.surface
        )

    def preview_calls(self, run_id: str, text: str, calls: list[ProposedCall]) -> Preview:
        preview = Preview(preview_id=f"pv_{next(self._ids)}", run_id=run_id, text=text)
        for call in calls:
            envelope = self.client.envelope(
                run_id,
                call.primitive,
                call.params,
                mode=call.mode,
                justification=f"operator: {text}"[:500],
            )
            if self.surface.get(call.primitive) is None:
                preview.items.append(
                    PreviewItem(call, envelope, False, f"'{call.primitive}' is not in the registry")
                )
                continue
            verdict = self.client.validate(envelope)
            preview.items.append(
                PreviewItem(
                    call,
                    envelope,
                    bool(verdict["valid"]),
                    None if verdict["valid"] else str(verdict.get("message")),
                )
            )
        self._previews[preview.preview_id] = preview
        return preview

    def preview(self, run_id: str, text: str) -> Preview:
        calls = self.translator.translate(text, self.context(run_id))
        return self.preview_calls(run_id, text, calls)

    def get(self, preview_id: str) -> Preview | None:
        return self._previews.get(preview_id)

    def execute(self, preview_id: str) -> list[dict[str, Any]]:
        """Submit a preview's valid calls; nothing that failed validation is ever sent."""
        preview = self._previews.get(preview_id)
        if preview is None:
            msg = f"unknown preview '{preview_id}'"
            raise KeyError(msg)
        replies = [self.client.submit_envelope(item.envelope) for item in preview.executable]
        preview.executed = True
        return replies


def run_operator_cli(
    client: SwarmClient,
    run_id: str,
    text: str,
    *,
    out: TextIO,
    assume_yes: bool = False,
    confirm: Callable[[str], str] = input,
) -> int:
    """`swarm operator RUN "text"`: print the preview, ask, then submit."""
    agent = OperatorAgent(client)
    preview = agent.preview(run_id, text)
    if not preview.items:
        out.write("operator: no primitive matches that request. Try `swarm help`.\n")
        return 2
    out.write(f"operator preview ({preview.preview_id}) for: {text}\n")
    for item in preview.items:
        out.write("  " + item.describe() + "\n")
        if not item.valid:
            prim = agent.surface.get(item.call.primitive)
            if prim is not None:
                out.write("    " + primitive_help(prim).replace("\n", "\n    ") + "\n")
    if not preview.executable:
        out.write("nothing to execute\n")
        return 2
    if not assume_yes and confirm("execute? [y/N] ").strip().lower() not in {"y", "yes"}:
        out.write("cancelled; nothing was submitted\n")
        return 0
    statuses = []
    for reply in agent.execute(preview.preview_id):
        statuses.append(reply["status"])
        detail = reply.get("error_code") or ""
        out.write(f"  {reply['status']} {reply['command_id']} {detail}".rstrip() + "\n")
    if "rejected" in statuses:
        return 1
    return 3 if "pending_approval" in statuses else 0


__all__ = ["OperatorAgent", "Preview", "PreviewItem", "run_operator_cli"]
