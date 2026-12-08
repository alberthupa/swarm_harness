"""Execution-plane MessageRouter: enforces topology matrix on messaging & shared-state (M4-T3)."""

from __future__ import annotations

from typing import Any

from swarm_harness.core.domain import (
    ACTIVE_AGENT_STATES,
    Actor,
    ActorKind,
    CommandStatus,
    RunId,
    RunProjectionSet,
    TopologyDecision,
    TopologyGraph,
    TopologyOperation,
    parse_agent_state,
)
from swarm_harness.core.kernel import (
    CommandBus,
    CommandContext,
    EmittedEvent,
    HandlerOutput,
    PendingEffectSpec,
)
from swarm_harness.core.planes.execution.topology import TopologyService

BROADCAST_TARGETS: frozenset[str] = frozenset({"*", "broadcast", "all"})


def format_routed_message(
    *,
    sender_id: str,
    sender_kind: ActorKind,
    body: str,
    channel: str | None = None,
) -> str:
    """Format an allowed message delivered to a target session."""
    chan_attr = f' channel="{channel}"' if channel else ""
    return (
        f'<swarm-message from="{sender_id}" kind="{sender_kind.value}"{chan_attr}>\n'
        f"{body}\n"
        "</swarm-message>"
    )


class MessageRouter:
    """Topology-enforcing router for inter-agent messages and shared-state access (arch §10.3).

    Invariants (arch_summary.md §1.2 rule 3, D5, §10.3):
    - Every agent-to-agent message and shared-state operation is checked against the active
      TopologyGraph derived from projections.
    - Denied messages/operations emit a logged denial event + `primitive.rejected` with a
      structured reason and emit ZERO delivery effects, so denied messages are never delivered.
    """

    def __init__(self, bus: CommandBus, topology_service: TopologyService) -> None:
        self._bus = bus
        self._topology_service = topology_service
        self._bus.register_handler("message.send", self._handle_message_send)

    def check_access(
        self,
        run_id: RunId,
        actor: Actor,
        operation: TopologyOperation,
        *,
        target: str | None = None,
        target_owner: str | None = None,
        namespace: str | None = None,
        projections: RunProjectionSet | None = None,
    ) -> tuple[TopologyDecision, TopologyGraph]:
        """Evaluate `(actor, operation, target)` against the live TopologyGraph for `run_id`."""
        graph = (
            self._topology_service.graph_from_projections(projections)
            if projections is not None
            else self._topology_service.current_graph(run_id)
        )
        decision = graph.evaluate(
            caller=actor.id,
            operation=operation,
            target=target,
            target_owner=target_owner,
            namespace=namespace,
            caller_kind=actor.kind,
        )
        return decision, graph

    def deny_access_output(
        self,
        ctx: CommandContext,
        *,
        operation: TopologyOperation,
        decision: TopologyDecision,
        graph: TopologyGraph,
        target: str | None = None,
        namespace: str | None = None,
    ) -> HandlerOutput:
        """Build a rejected HandlerOutput that logs `topology.access_denied` with zero effects."""
        denied_payload: dict[str, Any] = {
            "actor_id": ctx.envelope.actor.id,
            "actor_kind": ctx.envelope.actor.kind.value,
            "operation": operation.value,
            "topology": graph.kind.value,
            "reason": decision.reason,
            "code": decision.code,
        }
        if target is not None:
            denied_payload["target"] = target
        if namespace is not None:
            denied_payload["namespace"] = namespace

        return HandlerOutput(
            events=(
                EmittedEvent(event_type="topology.access_denied", payload=denied_payload),
                EmittedEvent(
                    event_type="primitive.rejected",
                    payload={
                        "command_id": str(ctx.envelope.command_id),
                        "envelope_id": str(ctx.envelope.envelope_id),
                        "primitive": ctx.envelope.primitive,
                        "reason": decision.reason,
                        "error_code": decision.code,
                    },
                ),
            ),
            status=CommandStatus.REJECTED,
            reason=decision.reason,
            error_code=decision.code,
        )

    def _deny_message(
        self,
        ctx: CommandContext,
        *,
        to: str,
        operation: TopologyOperation,
        decision: TopologyDecision,
        graph: TopologyGraph,
    ) -> HandlerOutput:
        return HandlerOutput(
            events=(
                EmittedEvent(
                    event_type="message.denied",
                    payload={
                        "from_id": ctx.envelope.actor.id,
                        "from_kind": ctx.envelope.actor.kind.value,
                        "to": to,
                        "operation": operation.value,
                        "topology": graph.kind.value,
                        "reason": decision.reason,
                        "code": decision.code,
                    },
                ),
                EmittedEvent(
                    event_type="primitive.rejected",
                    payload={
                        "command_id": str(ctx.envelope.command_id),
                        "envelope_id": str(ctx.envelope.envelope_id),
                        "primitive": ctx.envelope.primitive,
                        "reason": decision.reason,
                        "error_code": decision.code,
                    },
                ),
            ),
            status=CommandStatus.REJECTED,
            reason=decision.reason,
            error_code=decision.code,
        )

    def _handle_message_send(self, ctx: CommandContext) -> HandlerOutput:
        params = ctx.envelope.params
        to = str(params["to"])
        body = str(params["body"])
        channel = str(params["channel"]) if params.get("channel") is not None else None
        is_broadcast = to in BROADCAST_TARGETS
        operation = (
            TopologyOperation.MESSAGE_BROADCAST if is_broadcast else TopologyOperation.MESSAGE_SEND
        )

        proj = (
            ctx.projections
            if ctx.projections is not None
            else self._bus.state_store.projections(ctx.envelope.run_id)
        )
        decision, graph = self.check_access(
            ctx.envelope.run_id,
            ctx.envelope.actor,
            operation,
            target=None if is_broadcast else to,
            projections=proj,
        )
        if not decision.allowed:
            return self._deny_message(
                ctx,
                to=to,
                operation=operation,
                decision=decision,
                graph=graph,
            )

        active_roster = sorted(
            aid
            for aid, rec in proj.roster.agents.items()
            if parse_agent_state(rec.status) in ACTIVE_AGENT_STATES
        )
        if is_broadcast:
            recipients = [
                aid
                for aid in active_roster
                if not (
                    ctx.envelope.actor.kind is ActorKind.SWARM_AGENT
                    and aid == ctx.envelope.actor.id
                )
            ]
        else:
            if to not in active_roster:
                return self._deny_message(
                    ctx,
                    to=to,
                    operation=operation,
                    decision=TopologyDecision.deny(
                        f"Recipient '{to}' is not an active agent in the roster",
                        code="recipient_not_active",
                    ),
                    graph=graph,
                )
            recipients = [to]

        wire_text = format_routed_message(
            sender_id=ctx.envelope.actor.id,
            sender_kind=ctx.envelope.actor.kind,
            body=body,
            channel=channel,
        )
        sent_payload: dict[str, Any] = {
            "from_id": ctx.envelope.actor.id,
            "from_kind": ctx.envelope.actor.kind.value,
            "to": to,
            "recipients": recipients,
            "body": body,
            "topology": graph.kind.value,
            "topology_revision": graph.revision,
        }
        if channel is not None:
            sent_payload["channel"] = channel

        effects = tuple(
            PendingEffectSpec(
                kind="session.send",
                target_id=recipient,
                payload={
                    "agent_id": recipient,
                    "from_id": ctx.envelope.actor.id,
                    "text": wire_text,
                    "wait_until_idle": False,
                    "force": False,
                },
                supports_dedup=False,
            )
            for recipient in recipients
        )

        return HandlerOutput(
            events=(EmittedEvent(event_type="message.sent", payload=sent_payload),),
            pending_effects=effects,
            result={
                "delivered_to": recipients,
                "topology": graph.kind.value,
            },
        )


__all__ = ["BROADCAST_TARGETS", "MessageRouter", "format_routed_message"]
