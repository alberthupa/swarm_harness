"""Pure unit tests for base core.domain vocabulary (M0-T3)."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    AgentDirective,
    AgentId,
    CandidateId,
    Clock,
    CommandId,
    CommandOutcomeRecord,
    CommitBatch,
    Done,
    Effect,
    Effects,
    Emit,
    Envelope,
    EnvelopeId,
    EvalId,
    EvaluationRequest,
    EvaluationResult,
    EvaluatorPort,
    Event,
    EventId,
    HarnessCapabilityDescriptor,
    InterruptResult,
    PendingEffect,
    PendingEffectStatus,
    PhaseId,
    PluginContext,
    PluginInterface,
    PluginKind,
    Primitive,
    PrimitiveMode,
    ProposedPrimitive,
    RunId,
    SendReceipt,
    SessionEvent,
    SessionPort,
    SessionSpawnSpec,
    SessionState,
    SessionStatus,
    SessionSubscription,
    StoragePort,
    WorkspacePort,
)


def test_envelope_round_trip_with_all_fields() -> None:
    env = Envelope(
        envelope_id=EnvelopeId("env_01JMV9K2P8Q4R"),
        command_id=CommandId("cmd_01JMV9K2P8Q4R"),
        run_id=RunId("run_20261206_114500_a7f3"),
        actor=Actor(kind=ActorKind.SWARM_AGENT, id="bo"),
        mode=PrimitiveMode.PROPOSAL,
        primitive="interaction.switch",
        params={"protocol": "adversarial_reasoning", "preserve_competing": True},
        expected_revision={"phase": 3, "config": 7},
        cause=EventId("ev_eval_009"),
        idempotency_key="bo-turn-4-adv-switch",
        justification="Drafts converged on caching without benchmarking lock contention.",
    )

    as_dict = env.to_dict()
    assert as_dict["envelope_id"] == "env_01JMV9K2P8Q4R"
    assert as_dict["command_id"] == "cmd_01JMV9K2P8Q4R"
    assert as_dict["run_id"] == "run_20261206_114500_a7f3"
    assert as_dict["actor"] == {"kind": "swarm_agent", "id": "bo"}
    assert as_dict["mode"] == "proposal"
    assert as_dict["primitive"] == "interaction.switch"
    assert as_dict["expected_revision"] == {"phase": 3, "config": 7}
    assert as_dict["cause"] == "ev_eval_009"
    assert as_dict["idempotency_key"] == "bo-turn-4-adv-switch"
    assert as_dict["justification"] == env.justification

    assert Envelope.from_dict(as_dict) == env
    assert Envelope.from_json(env.to_json()) == env
    assert env.to_primitive() == Primitive(
        name="interaction.switch",
        params={"protocol": "adversarial_reasoning", "preserve_competing": True},
    )


def test_envelope_round_trip_minimal_optional_fields() -> None:
    env = Envelope(
        envelope_id=EnvelopeId("env_001"),
        command_id=CommandId("cmd_001"),
        run_id=RunId("run_001"),
        actor=Actor(kind=ActorKind.USER, id="alice"),
        mode=PrimitiveMode.COMMAND,
        primitive="run.status",
    )

    serialized = env.to_dict()
    assert "expected_revision" not in serialized
    assert "cause" not in serialized
    assert "idempotency_key" not in serialized
    assert "justification" not in serialized
    assert Envelope.from_json(env.to_json()) == env


def test_event_round_trip_with_provenance_fields() -> None:
    event = Event(
        event_id=EventId("ev_0001"),
        run_id=RunId("run_a7f3"),
        seq=12,
        type="topology.reconfigured",
        schema_version=1,
        timestamp="2026-12-06T12:00:00Z",
        actor=Actor(kind=ActorKind.POLICY, id="hybrid-v1"),
        payload={"graph": "mesh", "nodes": ["a1", "a2"]},
        phase_id=PhaseId("phase_02"),
        cause=EventId("ev_0000"),
    )

    as_dict = event.to_dict()
    assert as_dict["event_id"] == "ev_0001"
    assert as_dict["run_id"] == "run_a7f3"
    assert as_dict["seq"] == 12
    assert as_dict["type"] == "topology.reconfigured"
    assert as_dict["schema_version"] == 1
    assert as_dict["timestamp"] == "2026-12-06T12:00:00Z"
    assert as_dict["actor"] == {"kind": "policy", "id": "hybrid-v1"}
    assert as_dict["phase_id"] == "phase_02"
    assert as_dict["cause"] == "ev_0000"
    assert Event.from_dict(as_dict) == event
    assert Event.from_json(event.to_json()) == event


def test_event_round_trip_minimal_fields() -> None:
    event = Event(
        event_id=EventId("ev_0002"),
        run_id=RunId("run_a7f3"),
        seq=1,
        type="run.created",
        timestamp="2026-12-06T12:00:00Z",
        actor=Actor(kind=ActorKind.USER, id="albert"),
    )

    as_dict = event.to_dict()
    assert as_dict["schema_version"] == 1
    assert "phase_id" not in as_dict
    assert "cause" not in as_dict
    assert Event.from_json(event.to_json()) == event


def test_effects_variants() -> None:
    effects: list[Effect] = [
        AgentDirective(to=AgentId("bo"), text="Review candidate H1"),
        ProposedPrimitive(
            primitive=Primitive(name="evaluation.request", params={"category": "artifact"}),
            justification="Need independent verification",
            cause=EventId("ev_001"),
        ),
        Emit(event_type="phase.exit_condition_met", payload={"reason": "quorum"}),
        Done(result={"selected": "cand-H1"}),
    ]
    assert len(effects) == 4
    assert isinstance(effects[0], AgentDirective)
    assert isinstance(effects[1], ProposedPrimitive)
    assert isinstance(effects[2], Emit)
    assert isinstance(effects[3], Done)


def test_port_and_plugin_protocols_are_structurally_implementable() -> None:
    class FakeClock:
        def now(self) -> datetime:
            return datetime(2026, 12, 6, 12, 0, tzinfo=UTC)

        def monotonic(self) -> float:
            return 1.0

    class FakeSubscription:
        def __iter__(self) -> Iterator[SessionEvent]:
            return self

        def __next__(self) -> SessionEvent:
            raise StopIteration

        def close(self) -> None:
            return None

    class FakeSession:
        def spawn(self, spec: SessionSpawnSpec) -> str:
            return "sess_1"

        def send(
            self,
            session_id: str,
            message: str,
            *,
            wait_until_idle: bool = True,
            force: bool = False,
            timeout_s: float | None = None,
        ) -> SendReceipt:
            return SendReceipt(session_id=session_id, delivered=True)

        def interrupt(
            self,
            session_id: str,
            *,
            timeout_s: float | None = None,
        ) -> InterruptResult:
            return InterruptResult(session_id=session_id, outcome="stopped")

        def stop(self, session_id: str, *, remove: bool = True) -> SessionStatus:
            return SessionStatus(session_id=session_id, state=SessionState.EXITED)

        def read(self, session_id: str, *, tail_lines: int | None = None) -> str:
            return ""

        def status(self, session_id: str) -> SessionStatus:
            return SessionStatus(session_id=session_id, state=SessionState.IDLE)

        def list_sessions(
            self,
            *,
            run_id: RunId | None = None,
            labels: Mapping[str, str] | None = None,
            include_finished: bool = False,
        ) -> Sequence[SessionStatus]:
            return ()

        def subscribe(self, run_id: RunId) -> SessionSubscription:
            return FakeSubscription()

        def capability_descriptor(self, harness: str) -> HarnessCapabilityDescriptor | None:
            return None

    class FakeEvaluator:
        def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
            return EvaluationResult(
                eval_id=request.eval_id,
                run_id=request.run_id,
                at_seq=1,
                category=request.category,
            )

    class FakeStorage:
        def append_events(self, run_id: RunId, events: Sequence[Event]) -> None:
            return None

        def load_events(
            self,
            run_id: RunId,
            *,
            after_seq: int = 0,
            up_to_seq: int | None = None,
        ) -> Sequence[Event]:
            return ()

        def last_seq(self, run_id: RunId) -> int:
            return 0

        def list_runs(self) -> Sequence[RunId]:
            return ()

        def save_projection(self, run_id: RunId, name: str, data: Mapping[str, Any]) -> None:
            return None

        def load_projection(self, run_id: RunId, name: str) -> Mapping[str, Any] | None:
            return None

        def delete_projections(self, run_id: RunId) -> None:
            return None

        def save_blob(self, run_id: RunId, key: str, content: bytes) -> str:
            return key

        def load_blob(self, run_id: RunId, key: str) -> bytes:
            return b""

        def commit(self, batch: CommitBatch) -> None:
            return None

        def load_pending_effects(
            self,
            run_id: RunId | None = None,
            *,
            statuses: Sequence[PendingEffectStatus] | None = None,
        ) -> Sequence[PendingEffect]:
            return ()

        def update_pending_effect(
            self,
            run_id: RunId,
            effect_id: str,
            *,
            status: PendingEffectStatus,
            attempts: int | None = None,
            last_error: str | None = None,
        ) -> PendingEffect:
            return PendingEffect(
                effect_id=effect_id,
                run_id=run_id,
                at_seq=1,
                kind="session.spawn",
                target_id="sess_1",
                status=status,
            )

        def load_command_outcome(
            self,
            run_id: RunId,
            *,
            command_id: CommandId | None = None,
            idempotency_key: str | None = None,
        ) -> CommandOutcomeRecord | None:
            return None

    class FakeWorkspace:
        def create(self, run_id: RunId, name: str, *, base_ref: str) -> str:
            return "tree_root"

        def checkout(self, run_id: RunId, tree_id: str, ref: str) -> str:
            return ref

        def branch(self, run_id: RunId, source_tree: str, new_name: str) -> str:
            return new_name

        def merge(self, run_id: RunId, target_tree: str, source_ref: str) -> Mapping[str, Any]:
            return {"merged": True}

        def diff(self, run_id: RunId, base_ref: str, head_ref: str) -> str:
            return ""

        def promote(self, run_id: RunId, tree_id: str, target_ref: str) -> str:
            return target_ref

        def list_trees(self, run_id: RunId) -> Sequence[Mapping[str, Any]]:
            return ()

    class FakePluginContext:
        def __init__(self) -> None:
            self._clock = FakeClock()

        @property
        def run_id(self) -> RunId:
            return RunId("run_1")

        @property
        def phase_id(self) -> PhaseId | None:
            return PhaseId("phase_1")

        @property
        def clock(self) -> Clock:
            return self._clock

        @property
        def state(self) -> Mapping[str, Any]:
            return {}

    class FakePlugin:
        @property
        def id(self) -> str:
            return "topology.isolated"

        @property
        def version(self) -> str:
            return "0.1.0"

        @property
        def kind(self) -> PluginKind:
            return PluginKind.TOPOLOGY

        @property
        def config_schema(self) -> Mapping[str, Any]:
            return {"type": "object"}

        def on_activate(self, ctx: PluginContext, config: Mapping[str, Any]) -> Effects:
            return ()

        def on_event(self, ctx: PluginContext, event: Event) -> Effects:
            return ()

        def on_deactivate(self, ctx: PluginContext) -> Effects:
            return ()

    assert isinstance(FakeClock(), Clock)
    assert isinstance(FakeSession(), SessionPort)
    assert isinstance(FakeEvaluator(), EvaluatorPort)
    assert isinstance(FakeStorage(), StoragePort)
    assert isinstance(FakeWorkspace(), WorkspacePort)
    assert isinstance(FakePluginContext(), PluginContext)
    assert isinstance(FakePlugin(), PluginInterface)

    req = EvaluationRequest(
        eval_id=EvalId("eval_1"),
        run_id=RunId("run_1"),
        category="artifact",
        candidate_ids=(CandidateId("cand-a"),),
    )
    res = FakeEvaluator().evaluate(req)
    assert res.eval_id == req.eval_id
