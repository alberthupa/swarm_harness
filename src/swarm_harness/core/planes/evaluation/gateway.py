"""Evaluation-plane EvaluationGateway: independent evaluation & firewall (M5-T5)."""

from __future__ import annotations

import copy
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from swarm_harness.core.domain import (
    DEFAULT_PROTECTED_PATHS,
    Actor,
    ActorKind,
    CandidateId,
    CommandId,
    CommandStatus,
    Envelope,
    EnvelopeId,
    EvalId,
    EvaluationRequest,
    EvaluatorIdentityError,
    EvaluatorPort,
    Event,
    PrimitiveMode,
    RunId,
    assert_independent_evaluator,
)
from swarm_harness.core.kernel import (
    CommandBus,
    CommandContext,
    EmittedEvent,
    HandlerOutput,
    KernelScheduler,
    internal_command_ids,
)


def _reject(
    ctx: CommandContext,
    *,
    reason: str,
    error_code: str,
    extra_events: tuple[EmittedEvent, ...] = (),
) -> HandlerOutput:
    return HandlerOutput(
        events=(
            *extra_events,
            EmittedEvent(
                event_type="primitive.rejected",
                payload={
                    "command_id": str(ctx.envelope.command_id),
                    "envelope_id": str(ctx.envelope.envelope_id),
                    "primitive": ctx.envelope.primitive,
                    "reason": reason,
                    "error_code": error_code,
                },
            ),
        ),
        status=CommandStatus.REJECTED,
        reason=reason,
        error_code=error_code,
    )


@dataclass(frozen=True, slots=True)
class CleanRoomContext:
    """Clean-room filesystem paths registered for a run's independent artifact evaluation."""

    base_dir: str | None = None
    candidate_dirs: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    allowed_paths: tuple[str, ...] = ()
    protected_paths: tuple[str, ...] = DEFAULT_PROTECTED_PATHS
    timeout_seconds: float = 30.0

    def __post_init__(self) -> None:
        if not isinstance(self.candidate_dirs, MappingProxyType):
            object.__setattr__(
                self,
                "candidate_dirs",
                MappingProxyType({str(k): str(v) for k, v in self.candidate_dirs.items()}),
            )


class EvaluationGateway:
    """Routes evaluation requests to independent EvaluatorPorts and records results via bus.

    Invariants (arch_summary.md §1.2 #4, §5.1, §12.1-12.2):
    - Producer != Evaluator: an evaluator identity can never match any evaluated candidate's
      `author_id` or a registered roster agent's id. Self-verification attempts are rejected and
      logged as `evaluation.denied`.
    - Evaluation results enter state ONLY via the internal `evaluation.completed` primitive
      submitted by `Actor(SERVICE, "evaluator_service")` through `CommandBus`.
    - Late/stale results (where a candidate moved to a newer revision before completion) are
      stored for history with `stale=True` so decision protocols do not treat them as current.
    """

    def __init__(
        self,
        bus: CommandBus,
        *,
        evaluators: Mapping[str, EvaluatorPort] | None = None,
        default_evaluator_id: str | None = None,
        scheduler: KernelScheduler | None = None,
        auto_execute: bool = True,
    ) -> None:
        self._bus = bus
        self._evaluators: dict[str, EvaluatorPort] = (
            dict(evaluators) if evaluators is not None else {}
        )
        self._default_evaluator_id = default_evaluator_id or (
            next(iter(self._evaluators.keys())) if self._evaluators else None
        )
        self._scheduler = scheduler
        self._auto_execute = auto_execute
        self._clean_room_contexts: dict[RunId, CleanRoomContext] = {}
        self._service_actor = Actor(kind=ActorKind.SERVICE, id="evaluator_service")
        self._seq_lock = threading.Lock()
        self._eval_seq_by_run: dict[RunId, int] = {}
        self._cmd_seq_by_run: dict[RunId, int] = {}

        self._bus.register_handler("evaluation.configure", self._handle_configure)
        self._bus.register_handler("evaluation.request", self._handle_request)
        self._bus.register_handler("evaluation.completed", self._handle_completed)
        self._bus.register_handler("evaluation.show", self._handle_show)

        if self._scheduler is not None:
            self._unsubscribe = self._scheduler.subscribe(
                self._on_event,
                event_types=("evaluation.requested",),
            )
        else:
            self._unsubscribe = self._bus.subscribe(self._on_event)

    def close(self) -> None:
        """Detach event subscription."""
        self._unsubscribe()

    def register_evaluator(self, evaluator_id: str, evaluator: EvaluatorPort) -> None:
        if not evaluator_id.strip():
            msg = "evaluator_id must be non-empty"
            raise ValueError(msg)
        self._evaluators[evaluator_id] = evaluator
        if self._default_evaluator_id is None:
            self._default_evaluator_id = evaluator_id

    def register_clean_room_context(
        self,
        run_id: RunId,
        *,
        base_dir: str | None = None,
        candidate_dirs: Mapping[str, str] | None = None,
        allowed_paths: Sequence[str] = (),
        protected_paths: Sequence[str] = DEFAULT_PROTECTED_PATHS,
        timeout_seconds: float = 30.0,
    ) -> None:
        """Attach clean-room checkout directories and firewall path rules for a run."""
        self._clean_room_contexts[run_id] = CleanRoomContext(
            base_dir=base_dir,
            candidate_dirs=dict(candidate_dirs) if candidate_dirs is not None else {},
            allowed_paths=tuple(str(p) for p in allowed_paths),
            protected_paths=tuple(str(p) for p in protected_paths),
            timeout_seconds=float(timeout_seconds),
        )

    def _next_eval_id(self, run_id: RunId, *, existing_count: int = 0) -> EvalId:
        with self._seq_lock:
            prev = max(self._eval_seq_by_run.get(run_id, 0), existing_count)
            seq = prev + 1
            self._eval_seq_by_run[run_id] = seq
        return EvalId(f"eval_{run_id}_{seq:04d}")

    def _next_cmd_ids(self, run_id: RunId, prefix: str) -> tuple[EnvelopeId, CommandId]:
        with self._seq_lock:
            seq = self._cmd_seq_by_run.get(run_id, 0) + 1
            self._cmd_seq_by_run[run_id] = seq
        return internal_command_ids(self._bus, run_id, prefix, seq)

    def _handle_configure(self, ctx: CommandContext) -> HandlerOutput:
        proj = (
            ctx.projections
            if ctx.projections is not None
            else self._bus.state_store.projections(ctx.envelope.run_id)
        )
        raw_evaluators = ctx.envelope.params["evaluators"]
        roster_ids = set(proj.roster.agents.keys())
        cleaned: list[dict[str, Any]] = []
        seen: set[str] = set()

        for idx, item in enumerate(raw_evaluators):
            if not isinstance(item, Mapping):
                return _reject(
                    ctx,
                    reason=f"evaluators[{idx}] must be an object",
                    error_code="invalid_evaluator_config",
                )
            eid = str(item.get("evaluator_id", "")).strip()
            if not eid:
                return _reject(
                    ctx,
                    reason=f"evaluators[{idx}] missing non-empty 'evaluator_id'",
                    error_code="invalid_evaluator_config",
                )
            if eid in seen:
                return _reject(
                    ctx,
                    reason=f"Duplicate evaluator_id '{eid}'",
                    error_code="duplicate_evaluator_id",
                )
            if eid in roster_ids:
                return _reject(
                    ctx,
                    reason=(
                        f"Producer-evaluator firewall violation: roster agent '{eid}' "
                        "cannot be configured as an evaluator"
                    ),
                    error_code="producer_evaluator_collision",
                    extra_events=(
                        EmittedEvent(
                            event_type="evaluation.denied",
                            payload={
                                "evaluator_id": eid,
                                "reason": f"Roster agent '{eid}' cannot act as evaluator",
                                "code": "producer_evaluator_collision",
                            },
                        ),
                    ),
                )
            seen.add(eid)
            cleaned.append(copy.deepcopy(dict(item)))

        return HandlerOutput(
            events=(
                EmittedEvent(event_type="evaluation.configured", payload={"evaluators": cleaned}),
            ),
            result={"evaluators": cleaned},
        )

    def _resolve_evaluator_id(
        self,
        requested: str | None,
        configured: Sequence[Mapping[str, Any]],
    ) -> str | None:
        if requested is not None and requested.strip():
            return requested.strip()
        for entry in configured:
            eid = entry.get("evaluator_id")
            if isinstance(eid, str) and eid.strip():
                return eid.strip()
        return self._default_evaluator_id

    def _handle_request(self, ctx: CommandContext) -> HandlerOutput:
        run_id = ctx.envelope.run_id
        proj = (
            ctx.projections
            if ctx.projections is not None
            else self._bus.state_store.projections(run_id)
        )
        params = ctx.envelope.params
        category = str(params["category"])
        raw_eval_id = params.get("evaluator_id")
        evaluator_id = self._resolve_evaluator_id(
            str(raw_eval_id) if raw_eval_id is not None else None,
            proj.evaluation.evaluators,
        )
        if evaluator_id is None:
            return _reject(
                ctx,
                reason="No independent evaluator configured or registered",
                error_code="evaluator_not_configured",
            )

        raw_cids = params.get("candidate_ids")
        if isinstance(raw_cids, (list, tuple)) and raw_cids:
            target_cids = [str(c) for c in raw_cids]
        else:
            target_cids = sorted(proj.candidates.candidates.keys())

        candidate_revisions: dict[str, int] = {}
        candidate_authors: dict[str, str] = {}
        for cid in target_cids:
            cand = proj.candidates.candidates.get(cid)
            if cand is None:
                return _reject(
                    ctx,
                    reason=f"Cannot evaluate unknown candidate '{cid}'",
                    error_code="unknown_candidate",
                )
            candidate_revisions[cid] = cand.current_revision
            candidate_authors[cid] = cand.author_id

        # Producer != Evaluator firewall check BEFORE dispatching or checking adapter registration.
        try:
            assert_independent_evaluator(evaluator_id, candidate_authors)
        except EvaluatorIdentityError as exc:
            denied_payload: dict[str, Any] = {
                "evaluator_id": evaluator_id,
                "reason": str(exc),
                "code": "producer_evaluator_collision",
            }
            if exc.candidate_id is not None:
                denied_payload["candidate_id"] = exc.candidate_id
            return _reject(
                ctx,
                reason=str(exc),
                error_code="producer_evaluator_collision",
                extra_events=(
                    EmittedEvent(event_type="evaluation.denied", payload=denied_payload),
                ),
            )

        adapter = self._evaluators.get(evaluator_id)
        if adapter is None:
            known = sorted(self._evaluators.keys())
            return _reject(
                ctx,
                reason=f"Unknown evaluator '{evaluator_id}' (registered: {known})",
                error_code="unknown_evaluator",
            )

        # Also check the concrete adapter's declared evaluator_id if exposed.
        adapter_declared_id = getattr(adapter, "evaluator_id", None)
        if isinstance(adapter_declared_id, str):
            try:
                assert_independent_evaluator(adapter_declared_id, candidate_authors)
            except EvaluatorIdentityError as exc:
                denied_payload = {
                    "evaluator_id": adapter_declared_id,
                    "reason": str(exc),
                    "code": "producer_evaluator_collision",
                }
                if exc.candidate_id is not None:
                    denied_payload["candidate_id"] = exc.candidate_id
                return _reject(
                    ctx,
                    reason=str(exc),
                    error_code="producer_evaluator_collision",
                    extra_events=(
                        EmittedEvent(event_type="evaluation.denied", payload=denied_payload),
                    ),
                )

        criteria_rev = (
            int(params["criteria_revision"])
            if params.get("criteria_revision") is not None
            else (proj.control.approved_objective_revision or 1)
        )
        eval_id = self._next_eval_id(run_id, existing_count=len(proj.evaluation.requests))
        payload: dict[str, Any] = {
            "eval_id": str(eval_id),
            "category": category,
            "evaluator_id": evaluator_id,
            "criteria_revision": criteria_rev,
            "candidate_ids": target_cids,
            "candidate_revisions": candidate_revisions,
            "candidate_authors": candidate_authors,
        }
        return HandlerOutput(
            events=(EmittedEvent(event_type="evaluation.requested", payload=payload),),
            result=dict(payload),
        )

    def _handle_completed(self, ctx: CommandContext) -> HandlerOutput:
        run_id = ctx.envelope.run_id
        proj = (
            ctx.projections
            if ctx.projections is not None
            else self._bus.state_store.projections(run_id)
        )
        params = ctx.envelope.params
        eval_id = str(params["eval_id"])
        req_rec = proj.evaluation.requests.get(eval_id)
        evaluator_id = str(req_rec["evaluator_id"]) if req_rec is not None else "eval:external"
        criteria_rev = int(req_rec["criteria_revision"]) if req_rec is not None else 1
        cand_revs = (
            {str(k): int(v) for k, v in req_rec.get("candidate_revisions", {}).items()}
            if req_rec is not None
            else {}
        )
        cand_authors = (
            {str(k): str(v) for k, v in req_rec.get("candidate_authors", {}).items()}
            if req_rec is not None
            else {cid: c.author_id for cid, c in proj.candidates.candidates.items()}
        )

        # Defense-in-depth firewall check on completion as well.
        try:
            assert_independent_evaluator(evaluator_id, cand_authors)
        except EvaluatorIdentityError as exc:
            return _reject(
                ctx,
                reason=str(exc),
                error_code="producer_evaluator_collision",
            )

        # Late-result applicability check (arch §12.2): if any evaluated candidate moved to a
        # newer revision before this result arrived, store it for history marked `stale=True`.
        stale = False
        for cid, eval_rev in cand_revs.items():
            current = proj.candidates.candidates.get(cid)
            if current is not None and current.current_revision != eval_rev:
                stale = True
                break

        adapter = self._evaluators.get(evaluator_id)
        evaluator_version = str(getattr(adapter, "version", "1.0.0"))

        payload: dict[str, Any] = {
            "eval_id": eval_id,
            "category": str(params["category"]),
            "at_seq": int(params["at_seq"]),
            "evaluator_id": evaluator_id,
            "evaluator_version": evaluator_version,
            "criteria_revision": criteria_rev,
            "candidate_revisions": cand_revs,
            "stale": stale,
        }
        if params.get("artifact") is not None:
            payload["artifact"] = copy.deepcopy(dict(params["artifact"]))
        if params.get("process") is not None:
            payload["process"] = copy.deepcopy(dict(params["process"]))
        if params.get("recommended_action") is not None:
            payload["recommended_action"] = str(params["recommended_action"])

        return HandlerOutput(
            events=(EmittedEvent(event_type="evaluation.completed", payload=payload),),
            result=dict(payload),
        )

    def _handle_show(self, ctx: CommandContext) -> HandlerOutput:
        proj = (
            ctx.projections
            if ctx.projections is not None
            else self._bus.state_store.projections(ctx.envelope.run_id)
        )
        raw_eid = ctx.envelope.params.get("eval_id")
        if raw_eid is not None:
            eid = str(raw_eid)
            rec = proj.evaluation.results.get(eid)
            return HandlerOutput(
                events=(),
                result={
                    "eval_id": eid,
                    "result": copy.deepcopy(dict(rec)) if rec is not None else None,
                },
            )
        return HandlerOutput(
            events=(),
            result={
                "latest_eval_id": proj.evaluation.latest_eval_id,
                "results": {k: copy.deepcopy(dict(v)) for k, v in proj.evaluation.results.items()},
                "evaluators": [copy.deepcopy(dict(e)) for e in proj.evaluation.evaluators],
            },
        )

    def execute_request_event(self, event: Event) -> None:
        """Run the independent EvaluatorPort for `evaluation.requested` and submit the result."""
        run_id = event.run_id
        payload = event.payload
        eval_id = EvalId(str(payload["eval_id"]))
        evaluator_id = str(payload["evaluator_id"])
        adapter = self._evaluators.get(evaluator_id)
        if adapter is None:
            return

        clean_ctx = self._clean_room_contexts.get(run_id)
        raw_cids = payload.get("candidate_ids", ())
        candidate_ids = tuple(CandidateId(str(c)) for c in raw_cids)
        cand_revs = {
            str(k): int(v) for k, v in dict(payload.get("candidate_revisions", {})).items()
        }
        cand_authors = {
            str(k): str(v) for k, v in dict(payload.get("candidate_authors", {})).items()
        }

        # Revision history per candidate (summary + artifact_ref per revision), so document
        # evaluators can compare a revision with its predecessor (M6-T6).
        cand_proj = self._bus.state_store.projections(run_id).candidates.candidates
        history: dict[str, list[dict[str, Any]]] = {}
        for cid in candidate_ids:
            rec = cand_proj.get(str(cid))
            if rec is None:
                continue
            history[str(cid)] = [
                {
                    "revision": int(r.get("revision", 0)),
                    "summary": r.get("summary"),
                    "artifact_ref": r.get("artifact_ref"),
                    "published_by": (
                        r["actor"].get("id") if isinstance(r.get("actor"), Mapping) else None
                    ),
                }
                for r in rec.revisions
            ]

        request = EvaluationRequest(
            eval_id=eval_id,
            run_id=run_id,
            category=str(payload["category"]),
            candidate_ids=candidate_ids,
            metadata={"candidate_history": history},
            criteria_revision=int(payload.get("criteria_revision", 1)),
            evaluator_id=evaluator_id,
            evaluator_version=str(getattr(adapter, "version", "1.0.0")),
            candidate_revisions=cand_revs,
            candidate_authors=cand_authors,
            base_dir=clean_ctx.base_dir if clean_ctx is not None else None,
            candidate_dirs=dict(clean_ctx.candidate_dirs) if clean_ctx is not None else {},
            allowed_paths=clean_ctx.allowed_paths if clean_ctx is not None else (),
            protected_paths=(
                clean_ctx.protected_paths if clean_ctx is not None else DEFAULT_PROTECTED_PATHS
            ),
            timeout_seconds=clean_ctx.timeout_seconds if clean_ctx is not None else 30.0,
            at_seq=event.seq,
        )

        result = adapter.evaluate(request)
        env_id, cmd_id = self._next_cmd_ids(run_id, "evalcomp")
        comp_params: dict[str, Any] = {
            "eval_id": str(result.eval_id),
            "category": result.category,
            "at_seq": result.at_seq,
            "artifact": copy.deepcopy(dict(result.artifact)),
            "process": copy.deepcopy(dict(result.process)),
        }
        if result.recommended_action is not None:
            comp_params["recommended_action"] = result.recommended_action

        self._bus.dispatch(
            Envelope(
                envelope_id=env_id,
                command_id=cmd_id,
                run_id=run_id,
                actor=self._service_actor,
                mode=PrimitiveMode.COMMAND,
                primitive="evaluation.completed",
                params=comp_params,
                cause=event.event_id,
            )
        )

    def _on_event(self, event: Event) -> None:
        if not self._auto_execute:
            return
        if event.type == "evaluation.requested":
            self.execute_request_event(event)


__all__ = ["CleanRoomContext", "EvaluationGateway"]
