"""Bounded priority worker coordinator and serialized completion handoff for evaluations."""

from __future__ import annotations

import contextlib
import itertools
import queue
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from swarmh.core.domain import (
    CandidateId,
    EvalId,
    EvaluationRequest,
    EvaluationResult,
    EvaluatorPort,
    EventId,
    PendingEffect,
    RunId,
)

EFFECT_KIND_EVALUATE = "evaluation.execute"
PRIORITY_DECISION = 0
PRIORITY_CHECKPOINT = 1


@dataclass(frozen=True, slots=True)
class EvaluationCompletion:
    """Thread-safe handoff payload produced by a worker for serialized bus commit."""

    run_id: RunId
    eval_id: EvalId
    purpose: str  # "checkpoint" | "decision"
    binding_digest: str
    evaluator_id: str
    category: str
    at_seq: int
    result: EvaluationResult | None = None
    error: Mapping[str, Any] | None = None
    cause_event_id: EventId | None = None


@dataclass(order=True, frozen=True, slots=True)
class _QueuedWork:
    priority: int
    seq: int
    is_stop: bool = field(compare=False, default=False)
    run_id: RunId = field(compare=False, default=RunId(""))
    eval_id: EvalId = field(compare=False, default=EvalId(""))
    purpose: str = field(compare=False, default="checkpoint")
    evaluator_id: str = field(compare=False, default="")
    binding_digest: str = field(compare=False, default="")
    request: EvaluationRequest | None = field(compare=False, default=None)
    cause_event_id: EventId | None = field(compare=False, default=None)


class EvaluationCoordinator:
    """Bounded priority-queued worker pool implementing `EffectDispatcher` for `evaluation.execute`.

    Concurrency & safety guarantees:
    - Bounded `queue.PriorityQueue` places `decision` (`priority=0`) ahead of `checkpoint` (`1`).
    - Worker threads NEVER call `CommandBus.dispatch` directly; they push `EvaluationCompletion`
      records into a single thread-safe completion queue drained serially under `runtime_lock`.
    - Deduplicates jobs by `(run_id, eval_id)` across outbox replay and `RunRecovery` scans.
    - Cancels queued/late replies for terminated runs cleanly.
    """

    def __init__(
        self,
        *,
        evaluator_lookup: Callable[[str], EvaluatorPort | None],
        completion_handler: Callable[[EvaluationCompletion], None] | None = None,
        runtime_lock: threading.RLock | None = None,
        max_workers: int = 2,
        max_queue_size: int = 32,
        async_mode: bool = True,
    ) -> None:
        self._evaluator_lookup = evaluator_lookup
        self._completion_handler = completion_handler
        self._runtime_lock = runtime_lock if runtime_lock is not None else threading.RLock()
        self._max_workers = max(1, int(max_workers))
        self._max_queue_size = max(1, int(max_queue_size))
        self._async_mode = async_mode

        self._lock = threading.Lock()
        self._closed = False
        self._counter = itertools.count(1)
        self._in_flight: set[tuple[str, str]] = set()
        self._delivering: int = 0
        self._cancelled_runs: set[str] = set()

        self._work_queue: queue.PriorityQueue[_QueuedWork] = queue.PriorityQueue(
            maxsize=self._max_queue_size
        )
        self._completion_queue: queue.SimpleQueue[EvaluationCompletion | None] = queue.SimpleQueue()

        self._workers: list[threading.Thread] = []
        self._pump_thread: threading.Thread | None = None
        if self._async_mode:
            for idx in range(self._max_workers):
                worker = threading.Thread(
                    target=self._worker_loop,
                    name=f"swarmh-eval-worker-{idx}",
                    daemon=True,
                )
                worker.start()
                self._workers.append(worker)
            self._pump_thread = threading.Thread(
                target=self._completion_pump_loop,
                name="swarmh-eval-completions",
                daemon=True,
            )
            self._pump_thread.start()

    def set_completion_handler(
        self,
        handler: Callable[[EvaluationCompletion], None],
        *,
        runtime_lock: threading.RLock | None = None,
    ) -> None:
        with self._lock:
            self._completion_handler = handler
            if runtime_lock is not None:
                self._runtime_lock = runtime_lock

    def bind_runtime_lock(self, lock: threading.RLock) -> None:
        with self._lock:
            self._runtime_lock = lock

    # ------------------------------------------------------------------ EffectDispatcher

    def can_handle(self, kind: str) -> bool:
        return kind == EFFECT_KIND_EVALUATE

    def dispatch(self, effect: PendingEffect) -> None:
        """Enqueue an immutable evaluation job from a committed `PendingEffect`."""
        if effect.kind != EFFECT_KIND_EVALUATE:
            return
        payload = effect.payload
        self.enqueue_payload(effect.run_id, payload)

    def enqueue_payload(self, run_id: RunId, payload: Mapping[str, Any]) -> bool:
        """Enqueue a serialized evaluation binding payload; deduplicated by `(run_id, eval_id)`."""
        eval_id = EvalId(str(payload["eval_id"]))
        purpose = str(payload.get("purpose", "checkpoint"))
        evaluator_id = str(payload["evaluator_id"])
        binding_digest = str(payload.get("binding_digest", ""))
        category = str(payload.get("category", "artifact"))
        at_seq = int(payload.get("at_seq", 0))
        raw_cause = payload.get("cause_event_id")
        cause_event_id = EventId(str(raw_cause)) if raw_cause else None

        req = EvaluationRequest(
            eval_id=eval_id,
            run_id=run_id,
            category=category,
            candidate_ids=tuple(CandidateId(str(c)) for c in payload.get("candidate_ids", ())),
            criteria_revision=int(payload.get("criteria_revision", 1)),
            metadata=dict(payload.get("metadata", {})),
            evaluator_id=evaluator_id,
            evaluator_version=str(payload.get("evaluator_version", "1.0.0")),
            candidate_revisions={
                str(k): int(v) for k, v in dict(payload.get("candidate_revisions", {})).items()
            },
            candidate_authors={
                str(k): str(v) for k, v in dict(payload.get("candidate_authors", {})).items()
            },
            base_dir=str(payload["base_dir"]) if payload.get("base_dir") is not None else None,
            candidate_dirs={
                str(k): str(v) for k, v in dict(payload.get("candidate_dirs", {})).items()
            },
            allowed_paths=tuple(str(p) for p in payload.get("allowed_paths", ())),
            protected_paths=tuple(str(p) for p in payload.get("protected_paths", ())),
            timeout_seconds=float(payload.get("timeout_seconds", 30.0)),
            at_seq=at_seq,
        )

        key = (str(run_id), str(eval_id))
        with self._lock:
            if self._closed or str(run_id) in self._cancelled_runs:
                return False
            if key in self._in_flight:
                return False
            self._in_flight.add(key)

        work = _QueuedWork(
            priority=PRIORITY_DECISION if purpose == "decision" else PRIORITY_CHECKPOINT,
            seq=next(self._counter),
            run_id=run_id,
            eval_id=eval_id,
            purpose=purpose,
            evaluator_id=evaluator_id,
            binding_digest=binding_digest,
            request=req,
            cause_event_id=cause_event_id,
        )

        if not self._async_mode:
            comp = self._execute_work(work)
            self._push_completion(comp)
            self.drain_completions()
            return True

        try:
            self._work_queue.put_nowait(work)
        except queue.Full:
            # Record a clean error completion so no committed pending request ever hangs.
            comp = EvaluationCompletion(
                run_id=run_id,
                eval_id=eval_id,
                purpose=purpose,
                binding_digest=binding_digest,
                evaluator_id=evaluator_id,
                category=category,
                at_seq=at_seq,
                result=None,
                error={
                    "code": "evaluator_queue_full",
                    "message": f"Evaluation worker queue is full (maxsize={self._max_queue_size})",
                },
                cause_event_id=cause_event_id,
            )
            with self._lock:
                self._in_flight.discard(key)
            self._push_completion(comp)
            return False
        return True

    def is_queue_full(self) -> bool:
        return self._work_queue.full()

    def is_in_flight(self, run_id: RunId, eval_id: str) -> bool:
        with self._lock:
            return (str(run_id), str(eval_id)) in self._in_flight

    def cancel_run(self, run_id: RunId) -> None:
        """Mark `run_id` cancelled so queued work is skipped and late replies are discarded."""
        rid = str(run_id)
        with self._lock:
            self._cancelled_runs.add(rid)
            self._in_flight = {k for k in self._in_flight if k[0] != rid}

    def _execute_work(self, work: _QueuedWork) -> EvaluationCompletion:
        assert work.request is not None
        req = work.request
        key = (str(work.run_id), str(work.eval_id))
        try:
            with self._lock:
                if self._closed or str(work.run_id) in self._cancelled_runs:
                    return EvaluationCompletion(
                        run_id=work.run_id,
                        eval_id=work.eval_id,
                        purpose=work.purpose,
                        binding_digest=work.binding_digest,
                        evaluator_id=work.evaluator_id,
                        category=req.category,
                        at_seq=req.at_seq,
                        error={"code": "cancelled", "message": "Run terminated"},
                        cause_event_id=work.cause_event_id,
                    )
            adapter = self._evaluator_lookup(work.evaluator_id)
            if adapter is None:
                return EvaluationCompletion(
                    run_id=work.run_id,
                    eval_id=work.eval_id,
                    purpose=work.purpose,
                    binding_digest=work.binding_digest,
                    evaluator_id=work.evaluator_id,
                    category=req.category,
                    at_seq=req.at_seq,
                    error={
                        "code": "unknown_evaluator",
                        "message": f"Evaluator '{work.evaluator_id}' is not registered",
                    },
                    cause_event_id=work.cause_event_id,
                )
            result = adapter.evaluate(req)
            return EvaluationCompletion(
                run_id=work.run_id,
                eval_id=work.eval_id,
                purpose=work.purpose,
                binding_digest=work.binding_digest,
                evaluator_id=work.evaluator_id,
                category=result.category,
                at_seq=result.at_seq,
                result=result,
                error=None,
                cause_event_id=work.cause_event_id,
            )
        except Exception as exc:
            return EvaluationCompletion(
                run_id=work.run_id,
                eval_id=work.eval_id,
                purpose=work.purpose,
                binding_digest=work.binding_digest,
                evaluator_id=work.evaluator_id,
                category=req.category,
                at_seq=req.at_seq,
                result=None,
                error={
                    "code": "worker_error",
                    "message": f"{type(exc).__name__}: {exc}",
                },
                cause_event_id=work.cause_event_id,
            )
        finally:
            with self._lock:
                self._in_flight.discard(key)

    def _push_completion(self, comp: EvaluationCompletion) -> None:
        with self._lock:
            self._delivering += 1
        self._completion_queue.put(comp)

    def _worker_loop(self) -> None:
        while True:
            item = self._work_queue.get()
            if item.is_stop:
                return
            comp = self._execute_work(item)
            with self._lock:
                if self._closed or str(comp.run_id) in self._cancelled_runs:
                    continue
            self._push_completion(comp)

    def _deliver_one(self, comp: EvaluationCompletion) -> None:
        try:
            with self._lock:
                if self._closed or str(comp.run_id) in self._cancelled_runs:
                    return
                handler = self._completion_handler
                rlock = self._runtime_lock
            if handler is None:
                return
            with rlock, contextlib.suppress(Exception):
                handler(comp)
        finally:
            with self._lock:
                self._delivering = max(0, self._delivering - 1)

    def _completion_pump_loop(self) -> None:
        while True:
            comp = self._completion_queue.get()
            if comp is None:
                return
            self._deliver_one(comp)

    def drain_completions(self) -> int:
        """Synchronously drain any queued completions under `runtime_lock`."""
        count = 0
        while True:
            try:
                comp = self._completion_queue.get_nowait()
            except queue.Empty:
                break
            if comp is None:
                break
            self._deliver_one(comp)
            count += 1
        return count

    def wait_idle(self, timeout_s: float = 10.0) -> bool:
        """Wait until all queued/in-flight jobs and completions have finished (test helper)."""
        import time

        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            with self._lock:
                idle = not self._in_flight and self._delivering == 0
            if idle and self._work_queue.empty() and self._completion_queue.empty():
                return True
            time.sleep(0.01)
        return False

    def close(self) -> None:
        """Shut down worker threads and completion pump cleanly."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._in_flight.clear()
        for _ in self._workers:
            with contextlib.suppress(queue.Full):
                self._work_queue.put_nowait(
                    _QueuedWork(priority=99, seq=next(self._counter), is_stop=True)
                )
        for worker in self._workers:
            worker.join(timeout=2.0)
        self._workers.clear()
        if self._pump_thread is not None:
            self._completion_queue.put(None)
            self._pump_thread.join(timeout=2.0)
            self._pump_thread = None


__all__ = [
    "EFFECT_KIND_EVALUATE",
    "PRIORITY_CHECKPOINT",
    "PRIORITY_DECISION",
    "EvaluationCompletion",
    "EvaluationCoordinator",
]
