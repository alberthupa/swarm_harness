"""Evaluation-plane EvaluationGateway: independent evaluation, checkpoints & firewall."""

from __future__ import annotations

import copy
import hashlib
import json
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from swarmh.core.domain import (
    ACTIVE_AGENT_STATES,
    DEFAULT_PROTECTED_PATHS,
    Actor,
    ActorKind,
    BlobNotFoundError,
    CandidateId,
    CommandId,
    CommandStatus,
    Envelope,
    EnvelopeId,
    EvalId,
    EvaluationRequest,
    EvaluatorConfigValidator,
    EvaluatorIdentityError,
    EvaluatorPort,
    Event,
    PrimitiveMode,
    RunId,
    RunProjectionSet,
    StoragePort,
    assert_independent_evaluator,
    configured_deterministic_decision_binding,
    parse_agent_state,
)
from swarmh.core.kernel import (
    CommandBus,
    CommandContext,
    EmittedEvent,
    HandlerOutput,
    KernelScheduler,
    PendingEffectSpec,
    internal_command_ids,
)
from swarmh.core.planes.evaluation.coordinator import (
    EFFECT_KIND_EVALUATE,
    EvaluationCompletion,
    EvaluationCoordinator,
)

_ACTIVE_CHECKPOINT_STATUSES: frozenset[str] = frozenset(
    {"running", "evaluating", "deciding", "paused"}
)
_OPERATOR_READ_ACTORS: frozenset[ActorKind] = frozenset({ActorKind.USER, ActorKind.OPERATOR})
_PRIVATE_BLOB_PREFIX = "eval_private"


def _canonical_digest(obj: Any) -> str:
    encoded = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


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


def _denied_event(
    evaluator_id: str,
    reason: str,
    candidate_id: str | None = None,
) -> EmittedEvent:
    payload: dict[str, Any] = {
        "evaluator_id": evaluator_id,
        "reason": reason,
        "code": "producer_evaluator_collision",
    }
    if candidate_id is not None:
        payload["candidate_id"] = candidate_id
    return EmittedEvent(event_type="evaluation.denied", payload=payload)


def _parse_seq_suffix(raw_id: str) -> int:
    tail = raw_id.rsplit("_", 1)[-1]
    return int(tail) if tail.isdigit() else 0


def _exact_revision_entry(cand: Any, revision: int) -> Mapping[str, Any] | None:
    for entry in reversed(cand.revisions):
        if isinstance(entry, Mapping) and int(entry.get("revision", -1)) == revision:
            return entry
    return None


def _build_run_facts(proj: RunProjectionSet) -> dict[str, Any]:
    active_agents = sum(
        1
        for rec in proj.roster.agents.values()
        if parse_agent_state(rec.status) in ACTIVE_AGENT_STATES
    )
    publishers: set[str] = set()
    for cand in proj.candidates.candidates.values():
        if cand.author_id:
            publishers.add(cand.author_id)
        for rev in cand.revisions:
            actor = rev.get("actor")
            if isinstance(actor, Mapping) and actor.get("id"):
                publishers.add(str(actor["id"]))
    phase = proj.run_state.interaction_protocol or (
        proj.control.phases[-1].phase_id if proj.control.phases else ""
    )
    return {
        "phase": str(phase),
        "active_agents": active_agents,
        "hypotheses": len(proj.shared_state.hypotheses),
        "claims": len(proj.shared_state.claims),
        "publishers": len(publishers),
        "candidates": len(proj.candidates.candidates),
        "through_seq": proj.at_seq,
    }


def _annotate_live_staleness(
    checkpoint_rec: Mapping[str, Any],
    proj: RunProjectionSet,
) -> dict[str, Any]:
    """Attach read-time candidate freshness (`current` vs `superseded_by_rN`) without mutating."""
    out = copy.deepcopy(dict(checkpoint_rec))
    cp_body = out.get("checkpoint")
    if not isinstance(cp_body, dict):
        return out
    progress = cp_body.get("progress")
    if not isinstance(progress, dict):
        return out
    cands = progress.get("candidates")
    if not isinstance(cands, list):
        return out
    updated_rows: list[dict[str, Any]] = []
    for row in cands:
        if not isinstance(row, Mapping):
            continue
        rdict = dict(row)
        sid = str(rdict.get("subject_id", ""))
        obs_rev = rdict.get("observed_revision")
        live = proj.candidates.candidates.get(sid)
        if live is not None:
            rdict["current_revision"] = live.current_revision
            if rdict.get("verdict") == "unchecked":
                rdict["freshness"] = "unchecked"
            elif obs_rev is not None and live.current_revision > int(obs_rev):
                rdict["freshness"] = f"superseded_by_r{live.current_revision}"
            else:
                rdict["freshness"] = "current"
        updated_rows.append(rdict)
    progress["candidates"] = updated_rows
    return out


def _compute_checkpoint_delta(
    current_cp: Mapping[str, Any],
    proj: RunProjectionSet,
) -> dict[str, Any] | None:
    """Compare against the most recent earlier checkpoint with matching criteria & spec_digest."""
    cur_eval_id = str(current_cp.get("eval_id", ""))
    cur_req_seq = int(current_cp.get("requested_at_seq", 0))
    cur_criteria = current_cp.get("criteria_revision")
    cur_spec = current_cp.get("spec_digest")
    cur_body = current_cp.get("checkpoint")
    if not isinstance(cur_body, Mapping):
        return None
    cur_prog = cur_body.get("progress")
    if not isinstance(cur_prog, Mapping):
        return None

    prev_match: Mapping[str, Any] | None = None
    prev_key: tuple[int, str] = (-1, "")
    for eid, cp in proj.evaluation.checkpoints.items():
        if eid == cur_eval_id or cp.get("status") == "cancelled":
            continue
        req_seq = int(cp.get("requested_at_seq", 0))
        if (req_seq, eid) >= (cur_req_seq, cur_eval_id):
            continue
        if cp.get("criteria_revision") != cur_criteria or cp.get("spec_digest") != cur_spec:
            continue
        if (req_seq, eid) > prev_key:
            prev_key = (req_seq, eid)
            prev_match = cp

    if prev_match is None:
        return None
    prev_body = prev_match.get("checkpoint")
    if not isinstance(prev_body, Mapping):
        return None
    prev_prog = prev_body.get("progress")
    if not isinstance(prev_prog, Mapping):
        return None

    prev_rows = {
        str(r["subject_id"]): r
        for r in prev_prog.get("candidates", ())
        if isinstance(r, Mapping) and "subject_id" in r
    }
    deltas: list[dict[str, Any]] = []
    for row in cur_prog.get("candidates", ()):
        if not isinstance(row, Mapping) or "subject_id" not in row:
            continue
        sid = str(row["subject_id"])
        prev_r = prev_rows.get(sid)
        curr_passed = int(row.get("required_passed", 0))
        curr_total = int(row.get("required_total", 0))
        curr_bps = int(row.get("score_bps", 0))
        if prev_r is None or prev_r.get("verdict") == "unchecked":
            deltas.append(
                {
                    "subject_id": sid,
                    "status": "new",
                    "curr_passed": curr_passed,
                    "required_total": curr_total,
                    "summary": f"{sid} is new ({curr_passed}/{curr_total})",
                }
            )
            continue
        prev_passed = int(prev_r.get("required_passed", 0))
        prev_bps = int(prev_r.get("score_bps", 0))
        if curr_bps > prev_bps:
            dstatus = "improved"
        elif curr_bps < prev_bps:
            dstatus = "regressed"
        else:
            dstatus = "unchanged"
        deltas.append(
            {
                "subject_id": sid,
                "status": dstatus,
                "prev_passed": prev_passed,
                "curr_passed": curr_passed,
                "required_total": curr_total,
                "summary": (
                    f"{sid} {dstatus} ({prev_passed}/{curr_total} -> {curr_passed}/{curr_total})"
                ),
            }
        )
    return {
        "compared_to_eval_id": str(prev_match.get("eval_id", "")),
        "candidates": deltas,
    }


def _effective_timeout_seconds(
    clean_ctx: CleanRoomContext | None,
    profile_dict: Mapping[str, Any] | None,
) -> float:
    if clean_ctx is not None:
        return clean_ctx.timeout_seconds
    if isinstance(profile_dict, Mapping):
        limits = profile_dict.get("limits")
        if isinstance(limits, Mapping) and limits.get("timeout_seconds") is not None:
            return float(limits["timeout_seconds"])
    return 30.0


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
    """Routes evaluation & checkpoint requests to independent EvaluatorPorts via CommandBus."""

    def __init__(
        self,
        bus: CommandBus,
        *,
        evaluators: Mapping[str, EvaluatorPort] | None = None,
        default_evaluator_id: str | None = None,
        scheduler: KernelScheduler | None = None,
        auto_execute: bool = True,
        coordinator: EvaluationCoordinator | None = None,
        storage: StoragePort | None = None,
        max_checkpoints_per_run: int = 50,
        min_checkpoint_interval_seconds: float = 0.0,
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
        self._coordinator = coordinator
        self._storage = storage if storage is not None else bus.storage
        self._max_checkpoints_per_run = max(1, int(max_checkpoints_per_run))
        self._min_checkpoint_interval_seconds = max(0.0, float(min_checkpoint_interval_seconds))
        self._clean_room_contexts: dict[RunId, CleanRoomContext] = {}
        self._service_actor = Actor(kind=ActorKind.SERVICE, id="evaluator_service")
        self._seq_lock = threading.Lock()
        self._eval_seq_by_run: dict[RunId, int] = {}
        self._cp_seq_by_run: dict[RunId, int] = {}
        self._cmd_seq_by_run: dict[RunId, int] = {}
        self._last_agent_cp_ts: dict[RunId, float] = {}

        if self._coordinator is not None:
            self._coordinator.set_completion_handler(self.submit_completion)

        self._bus.register_handler("evaluation.configure", self._handle_configure)
        self._bus.register_handler("evaluation.request", self._handle_request)
        self._bus.register_handler("evaluation.checkpoint", self._handle_checkpoint)
        self._bus.register_handler("evaluation.completed", self._handle_completed)
        self._bus.register_handler("evaluation.show", self._handle_show)

        if self._scheduler is not None:
            self._unsubscribe = self._scheduler.subscribe(
                self._on_event,
                event_types=(
                    "evaluation.requested",
                    "evaluation.checkpoint.requested",
                    "run.terminated",
                ),
            )
        else:
            self._unsubscribe = self._bus.subscribe(self._on_event)

    @property
    def coordinator(self) -> EvaluationCoordinator | None:
        return self._coordinator

    def close(self) -> None:
        """Detach event subscription and close coordinator workers."""
        self._unsubscribe()
        if self._coordinator is not None:
            self._coordinator.close()

    def get_evaluator(self, evaluator_id: str) -> EvaluatorPort | None:
        return self._evaluators.get(evaluator_id)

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

    def _next_eval_id(
        self,
        run_id: RunId,
        *,
        existing_ids: Sequence[str] = (),
    ) -> EvalId:
        highest = max((_parse_seq_suffix(eid) for eid in existing_ids), default=0)
        with self._seq_lock:
            prev = max(self._eval_seq_by_run.get(run_id, 0), highest, len(existing_ids))
            seq = prev + 1
            self._eval_seq_by_run[run_id] = seq
        return EvalId(f"eval_{run_id}_{seq:04d}")

    def _next_checkpoint_id(
        self,
        run_id: RunId,
        *,
        existing_ids: Sequence[str] = (),
    ) -> EvalId:
        highest = max((_parse_seq_suffix(eid) for eid in existing_ids), default=0)
        with self._seq_lock:
            prev = max(self._cp_seq_by_run.get(run_id, 0), highest, len(existing_ids))
            seq = prev + 1
            self._cp_seq_by_run[run_id] = seq
        return EvalId(f"cp_{run_id}_{seq:04d}")

    def _next_cmd_ids(self, run_id: RunId, prefix: str) -> tuple[EnvelopeId, CommandId]:
        with self._seq_lock:
            seq = self._cmd_seq_by_run.get(run_id, 0) + 1
            self._cmd_seq_by_run[run_id] = seq
        return internal_command_ids(self._bus, run_id, prefix, seq)

    # ------------------------------------------------------------------ configure

    def _handle_configure(self, ctx: CommandContext) -> HandlerOutput:
        proj = (
            ctx.projections
            if ctx.projections is not None
            else self._bus.state_store.projections(ctx.envelope.run_id)
        )
        raw_evaluators = ctx.envelope.params["evaluators"]
        roster_map = {aid: aid for aid in proj.roster.agents}
        cleaned: list[dict[str, Any]] = []
        seen: set[str] = set()
        det_count = 0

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
            try:
                assert_independent_evaluator(eid, roster_map)
            except EvaluatorIdentityError as exc:
                return _reject(
                    ctx,
                    reason=(
                        f"Producer-evaluator firewall violation: roster agent '{eid}' "
                        "cannot be configured as an evaluator"
                    ),
                    error_code="producer_evaluator_collision",
                    extra_events=(_denied_event(eid, str(exc)),),
                )

            entry = copy.deepcopy(dict(item))
            adapter: Any = self._evaluators.get(eid)
            if isinstance(adapter, EvaluatorConfigValidator):
                det_count += 1
                if det_count > 1:
                    return _reject(
                        ctx,
                        reason="At most one deterministic evaluator profile is supported per run",
                        error_code="multiple_deterministic_profiles",
                    )
                try:
                    entry = copy.deepcopy(dict(adapter.validate_config(entry)))
                except (TypeError, ValueError) as exc:
                    return _reject(
                        ctx,
                        reason=f"Invalid config for evaluator '{eid}': {exc}",
                        error_code="invalid_evaluator_config",
                    )
            seen.add(eid)
            cleaned.append(entry)

        # If a deterministic evaluator has usage='both' or 'decision_only', enforce that it is
        # the sole decision-capable evaluator so a weaker alternative cannot bypass the gate.
        det_decision_ids = [
            str(e["evaluator_id"])
            for e in cleaned
            if str(e.get("usage", "")).strip() in {"both", "decision_only"}
            and (e.get("spec_digest") is not None or isinstance(e.get("profile"), Mapping))
        ]
        if det_decision_ids:
            other_decision_evals = [
                str(e["evaluator_id"])
                for e in cleaned
                if str(e["evaluator_id"]) not in det_decision_ids
                and str(e.get("usage", "")).strip() != "checkpoints_only"
            ]
            if other_decision_evals:
                return _reject(
                    ctx,
                    reason=(
                        f"Deterministic decision evaluator {det_decision_ids} cannot be paired "
                        f"with weaker decision evaluator(s) {other_decision_evals}"
                    ),
                    error_code="ambiguous_decision_evaluator",
                )

        return HandlerOutput(
            events=(
                EmittedEvent(event_type="evaluation.configured", payload={"evaluators": cleaned}),
            ),
            result={"evaluators": cleaned},
        )

    def _find_configured_entry(
        self,
        evaluator_id: str,
        configured: Sequence[Mapping[str, Any]],
    ) -> Mapping[str, Any] | None:
        for entry in configured:
            if str(entry.get("evaluator_id", "")).strip() == evaluator_id:
                return entry
        return None

    def _resolve_evaluator_id(
        self,
        requested: str | None,
        configured: Sequence[Mapping[str, Any]],
        *,
        for_checkpoint: bool = False,
    ) -> str | None:
        if requested is not None and requested.strip():
            return requested.strip()
        for entry in configured:
            eid = entry.get("evaluator_id")
            if not isinstance(eid, str) or not eid.strip():
                continue
            usage = str(entry.get("usage", "")).strip()
            if for_checkpoint:
                if usage in {"checkpoints_only", "both"} or "profile" in entry:
                    return eid.strip()
            elif usage != "checkpoints_only":
                return eid.strip()
        if for_checkpoint:
            return None
        return self._default_evaluator_id

    # ------------------------------------------------------------------ evaluation.checkpoint

    def _handle_checkpoint(self, ctx: CommandContext) -> HandlerOutput:
        run_id = ctx.envelope.run_id
        proj = (
            ctx.projections
            if ctx.projections is not None
            else self._bus.state_store.projections(run_id)
        )
        if proj.run_state.status not in _ACTIVE_CHECKPOINT_STATUSES:
            return _reject(
                ctx,
                reason=f"Cannot run checkpoint when run status is '{proj.run_state.status}'",
                error_code="run_not_active",
            )

        params = ctx.envelope.params
        raw_eval_id = params.get("evaluator_id")
        evaluator_id = self._resolve_evaluator_id(
            str(raw_eval_id) if raw_eval_id is not None else None,
            proj.evaluation.evaluators,
            for_checkpoint=True,
        )
        if evaluator_id is None:
            return _reject(
                ctx,
                reason="No checkpoint-capable deterministic evaluator configured for this run",
                error_code="checkpoint_not_configured",
            )

        cfg_entry = self._find_configured_entry(evaluator_id, proj.evaluation.evaluators)
        if cfg_entry is None:
            return _reject(
                ctx,
                reason=f"Evaluator '{evaluator_id}' is not configured for this run",
                error_code="checkpoint_not_configured",
            )
        usage = str(cfg_entry.get("usage", "")).strip()
        if usage == "decision_only":
            return _reject(
                ctx,
                reason=f"Evaluator '{evaluator_id}' is configured with usage='decision_only'",
                error_code="evaluator_usage_mismatch",
            )
        if usage not in {"checkpoints_only", "both"}:
            return _reject(
                ctx,
                reason=f"Evaluator '{evaluator_id}' does not permit checkpoints (usage='{usage}')",
                error_code="evaluator_usage_mismatch",
            )

        adapter = self._evaluators.get(evaluator_id)
        if adapter is None:
            known = sorted(self._evaluators.keys())
            return _reject(
                ctx,
                reason=f"Unknown evaluator '{evaluator_id}' (registered: {known})",
                error_code="unknown_evaluator",
            )

        # Quota & agent rate-limit enforcement.
        total_cps = len(proj.evaluation.checkpoints) + len(proj.evaluation.pending_checkpoints)
        if total_cps >= self._max_checkpoints_per_run:
            return _reject(
                ctx,
                reason=(
                    f"Per-run checkpoint quota reached "
                    f"({total_cps}/{self._max_checkpoints_per_run})"
                ),
                error_code="checkpoint_quota_exceeded",
            )
        now_mono = self._bus.clock.monotonic()
        if (
            ctx.envelope.actor.kind is ActorKind.SWARM_AGENT
            and self._min_checkpoint_interval_seconds > 0.0
        ):
            last_ts = self._last_agent_cp_ts.get(run_id)
            if last_ts is not None and (now_mono - last_ts) < self._min_checkpoint_interval_seconds:
                return _reject(
                    ctx,
                    reason=(
                        "Agent checkpoint rate limit exceeded "
                        f"(min interval {self._min_checkpoint_interval_seconds}s)"
                    ),
                    error_code="checkpoint_rate_limited",
                )

        # Criteria revision check (fail closed on mismatch).
        approved_rev = proj.control.approved_objective_revision or 1
        if params.get("criteria_revision") is not None:
            req_rev = int(params["criteria_revision"])
            if req_rev != approved_rev:
                return _reject(
                    ctx,
                    reason=(
                        f"criteria_revision mismatch: requested {req_rev}, "
                        f"approved is {approved_rev}"
                    ),
                    error_code="criteria_revision_mismatch",
                )
        criteria_rev = approved_rev

        # Resolve targets (either explicit tree_id or published candidates).
        raw_tree_id = params.get("tree_id")
        tree_id = str(raw_tree_id).strip() if raw_tree_id is not None else None
        raw_cids = params.get("candidate_ids")
        candidate_revisions: dict[str, int] = {}
        candidate_authors: dict[str, str] = {}
        producers_for_firewall: dict[str, str] = {aid: aid for aid in proj.roster.agents}
        targets: dict[str, dict[str, Any]] = {}
        target_cids: list[str] = []

        if tree_id:
            tree_rec = proj.workspace.trees.get(tree_id)
            if tree_rec is None:
                return _reject(
                    ctx,
                    reason=f"Cannot checkpoint unknown workspace tree '{tree_id}'",
                    error_code="unknown_tree",
                )
            target_cids = [tree_id]
            targets[tree_id] = {
                "subject_kind": "tree",
                "tree_id": tree_id,
                "tree_commit": str(tree_rec["head"]),
                "revision": None,
                "published_by": tree_rec.get("owner_agent_id"),
            }
            if tree_rec.get("owner_agent_id"):
                producers_for_firewall[f"{tree_id}:owner"] = str(tree_rec["owner_agent_id"])
        else:
            if isinstance(raw_cids, (list, tuple)) and raw_cids:
                target_cids = [str(c) for c in raw_cids]
            else:
                target_cids = sorted(proj.candidates.candidates.keys())

            for cid in target_cids:
                cand = proj.candidates.candidates.get(cid)
                if cand is None:
                    return _reject(
                        ctx,
                        reason=f"Cannot checkpoint unknown candidate '{cid}'",
                        error_code="unknown_candidate",
                    )
                candidate_revisions[cid] = cand.current_revision
                candidate_authors[cid] = cand.author_id
                producers_for_firewall[cid] = cand.author_id

                # Read exact revision entry (never inherit stale commit if latest omitted it).
                rev_entry = _exact_revision_entry(cand, cand.current_revision)
                exact_commit: str | None = None
                exact_tree_id: str | None = None
                published_by: str = cand.author_id
                pub_seq: int | None = None
                if rev_entry is not None:
                    raw_tc = rev_entry.get("tree_commit")
                    exact_commit = str(raw_tc) if raw_tc else None
                    raw_tid = rev_entry.get("tree_id")
                    exact_tree_id = str(raw_tid) if raw_tid else None
                    actor_info = rev_entry.get("actor")
                    if isinstance(actor_info, Mapping) and actor_info.get("id"):
                        published_by = str(actor_info["id"])
                    if rev_entry.get("at_seq") is not None:
                        pub_seq = int(rev_entry["at_seq"])
                producers_for_firewall[f"{cid}:publisher"] = published_by
                targets[cid] = {
                    "subject_kind": "candidate",
                    "revision": cand.current_revision,
                    "author_id": cand.author_id,
                    "published_by": published_by,
                    "published_at_seq": pub_seq,
                    "tree_id": exact_tree_id,
                    "tree_commit": exact_commit,
                }

        # Producer != Evaluator firewall check across roster, authors, and revision publishers.
        try:
            assert_independent_evaluator(evaluator_id, producers_for_firewall)
            adapter_declared_id = getattr(adapter, "evaluator_id", None)
            if isinstance(adapter_declared_id, str):
                assert_independent_evaluator(adapter_declared_id, producers_for_firewall)
        except EvaluatorIdentityError as exc:
            return _reject(
                ctx,
                reason=str(exc),
                error_code="producer_evaluator_collision",
                extra_events=(_denied_event(evaluator_id, str(exc), exc.candidate_id),),
            )

        profile_dict = copy.deepcopy(dict(cfg_entry.get("profile", {})))
        spec_digest = str(cfg_entry.get("spec_digest") or profile_dict.get("spec_digest") or "")
        run_facts = _build_run_facts(proj)
        through_seq = proj.at_seq
        phase = str(run_facts["phase"])
        base_sha = proj.workspace.base_sha

        binding = {
            "purpose": "checkpoint",
            "scope": "run" if (not target_cids and profile_dict.get("run_checks")) else "artifact",
            "evaluator_id": evaluator_id,
            "evaluator_version": str(getattr(adapter, "version", "1.0.0")),
            "criteria_revision": criteria_rev,
            "spec_digest": spec_digest,
            "phase": phase,
            "through_seq": through_seq,
            "base_sha": base_sha,
            "run_facts": run_facts,
            "targets": targets,
            "profile": profile_dict,
        }
        binding_digest = _canonical_digest(binding)
        facts_without_seq = {k: v for k, v in run_facts.items() if k != "through_seq"}
        coalesce_key = _canonical_digest(
            {
                "phase": phase,
                "criteria_revision": criteria_rev,
                "spec_digest": spec_digest,
                "tree_id": tree_id,
                "facts": facts_without_seq,
                "targets": {
                    k: {"rev": v.get("revision"), "commit": v.get("tree_commit")}
                    for k, v in sorted(targets.items())
                },
            }
        )

        # At most 1 pending checkpoint per run: coalesce identical, reject conflicting as busy.
        for pending_id, pending_rec in proj.evaluation.pending_checkpoints.items():
            if pending_rec.get("coalesce_key") == coalesce_key:
                return HandlerOutput(
                    events=(),
                    result={
                        "eval_id": pending_id,
                        "status": "pending",
                        "coalesced": True,
                        "through_seq": int(pending_rec.get("through_seq", through_seq)),
                        "criteria_revision": criteria_rev,
                        "spec_digest": spec_digest,
                    },
                )
            return _reject(
                ctx,
                reason=f"Another checkpoint '{pending_id}' is already pending for run '{run_id}'",
                error_code="checkpoint_busy",
            )

        if self._coordinator is not None and self._coordinator.is_queue_full():
            return _reject(
                ctx,
                reason="Evaluation worker queue is full; try again shortly",
                error_code="evaluator_queue_full",
            )

        existing_cp_ids = [
            *proj.evaluation.checkpoints.keys(),
            *proj.evaluation.pending_checkpoints.keys(),
        ]
        eval_id = self._next_checkpoint_id(run_id, existing_ids=existing_cp_ids)
        if ctx.envelope.actor.kind is ActorKind.SWARM_AGENT:
            self._last_agent_cp_ts[run_id] = now_mono

        req_payload: dict[str, Any] = {
            "eval_id": str(eval_id),
            "evaluator_id": evaluator_id,
            "criteria_revision": criteria_rev,
            "through_seq": through_seq,
            "spec_digest": spec_digest,
            "binding_digest": binding_digest,
            "phase": phase,
            "candidate_ids": target_cids,
            "candidate_revisions": candidate_revisions,
            "candidate_authors": candidate_authors,
            "run_facts": run_facts,
            "binding": binding,
            "coalesce_key": coalesce_key,
        }
        if tree_id is not None:
            req_payload["tree_id"] = tree_id

        clean_ctx = self._clean_room_contexts.get(run_id)
        has_run_checks = bool(profile_dict.get("run_checks"))
        has_checkable_artifacts = any(
            bool(t.get("tree_commit"))
            or (clean_ctx is not None and (cid in clean_ctx.candidate_dirs or clean_ctx.base_dir))
            for cid, t in targets.items()
        )

        # If no run checks and no checkable artifacts, close immediately as "waiting".
        if not has_run_checks and not has_checkable_artifacts:
            waiting_candidates: list[dict[str, Any]] = [
                {
                    "subject_id": cid,
                    "observed_revision": targets[cid].get("revision"),
                    "current_revision": targets[cid].get("revision"),
                    "freshness": "unchecked",
                    "verdict": "unchecked",
                    "score_bps": 0,
                    "required_passed": 0,
                    "required_total": 0,
                    "key_finding": "No immutable artifact on this revision",
                    "protected_path_violations": [],
                }
                for cid in sorted(targets.keys())
            ]
            waiting_cp = {
                "run_facts": run_facts,
                "progress": {
                    "status": "waiting",
                    "run_verdict": None,
                    "run_checks_passed": 0,
                    "run_checks_total": 0,
                    "total_candidates": len(waiting_candidates),
                    "checked_candidates": 0,
                    "passing_candidates": 0,
                    "failing_candidates": 0,
                    "unchecked_candidates": len(waiting_candidates),
                    "error_candidates": 0,
                    "best_candidate_id": None,
                    "best_score_bps": None,
                    "primary_metric_key": profile_dict.get("scoring", {}).get("primary_metric"),
                    "primary_metric_direction": profile_dict.get("scoring", {}).get(
                        "primary_metric_direction", "maximize"
                    ),
                    "best_metric_value": None,
                    "candidates": waiting_candidates,
                    "deltas": [],
                    "compared_to_eval_id": None,
                },
            }
            req_seq = proj.at_seq + 1
            return HandlerOutput(
                events=(
                    EmittedEvent(event_type="evaluation.checkpoint.requested", payload=req_payload),
                    EmittedEvent(
                        event_type="evaluation.checkpoint.completed",
                        payload={
                            "eval_id": str(eval_id),
                            "status": "waiting",
                            "at_seq": req_seq,
                            "requested_at_seq": req_seq,
                            "through_seq": through_seq,
                            "evaluator_id": evaluator_id,
                            "evaluator_version": str(getattr(adapter, "version", "1.0.0")),
                            "criteria_revision": criteria_rev,
                            "spec_digest": spec_digest,
                            "binding_digest": binding_digest,
                            "candidate_revisions": candidate_revisions,
                            "checkpoint": waiting_cp,
                        },
                    ),
                ),
                result={
                    "eval_id": str(eval_id),
                    "status": "waiting",
                    "through_seq": through_seq,
                    "criteria_revision": criteria_rev,
                    "spec_digest": spec_digest,
                },
            )

        job_payload: dict[str, Any] = {
            "eval_id": str(eval_id),
            "purpose": "checkpoint",
            "category": "process" if binding["scope"] == "run" else "artifact",
            "evaluator_id": evaluator_id,
            "evaluator_version": str(getattr(adapter, "version", "1.0.0")),
            "criteria_revision": criteria_rev,
            "candidate_ids": target_cids,
            "candidate_revisions": candidate_revisions,
            "candidate_authors": candidate_authors,
            "base_dir": clean_ctx.base_dir if clean_ctx is not None else None,
            "candidate_dirs": dict(clean_ctx.candidate_dirs) if clean_ctx is not None else {},
            "allowed_paths": list(clean_ctx.allowed_paths) if clean_ctx is not None else [],
            "protected_paths": list(
                clean_ctx.protected_paths if clean_ctx is not None else DEFAULT_PROTECTED_PATHS
            ),
            "timeout_seconds": _effective_timeout_seconds(clean_ctx, profile_dict),
            "at_seq": proj.at_seq + 1,
            "binding_digest": binding_digest,
            "metadata": {"deterministic_binding": binding},
        }

        pending_effects: tuple[PendingEffectSpec, ...] = ()
        if self._coordinator is not None and self._auto_execute:
            pending_effects = (
                PendingEffectSpec(
                    kind=EFFECT_KIND_EVALUATE,
                    target_id=str(eval_id),
                    payload=job_payload,
                    supports_dedup=True,
                ),
            )

        return HandlerOutput(
            events=(
                EmittedEvent(event_type="evaluation.checkpoint.requested", payload=req_payload),
            ),
            pending_effects=pending_effects,
            result={
                "eval_id": str(eval_id),
                "status": "pending",
                "through_seq": through_seq,
                "criteria_revision": criteria_rev,
                "spec_digest": spec_digest,
            },
        )

    # ------------------------------------------------------------------ evaluation.request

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
            for_checkpoint=False,
        )
        if evaluator_id is None:
            return _reject(
                ctx,
                reason="No independent evaluator configured or registered",
                error_code="evaluator_not_configured",
            )

        # Enforce usage on configured evaluators (even on explicit evaluator_id overrides).
        cfg_entry = self._find_configured_entry(evaluator_id, proj.evaluation.evaluators)
        if cfg_entry is not None and str(cfg_entry.get("usage", "")).strip() == "checkpoints_only":
            return _reject(
                ctx,
                reason=(
                    f"Evaluator '{evaluator_id}' is configured with usage='checkpoints_only' "
                    "and cannot run decision evaluations"
                ),
                error_code="evaluator_usage_mismatch",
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
            return _reject(
                ctx,
                reason=str(exc),
                error_code="producer_evaluator_collision",
                extra_events=(_denied_event(evaluator_id, str(exc), exc.candidate_id),),
            )

        adapter = self._evaluators.get(evaluator_id)
        if adapter is None:
            known = sorted(self._evaluators.keys())
            return _reject(
                ctx,
                reason=f"Unknown evaluator '{evaluator_id}' (registered: {known})",
                error_code="unknown_evaluator",
            )

        # Registration alone must not activate a config-validated deterministic verifier.
        adapter_any: Any = adapter
        is_deterministic = isinstance(adapter_any, EvaluatorConfigValidator)
        if is_deterministic and cfg_entry is None:
            return _reject(
                ctx,
                reason=f"Evaluator '{evaluator_id}' must be configured via evaluation.configure",
                error_code="evaluator_not_configured",
            )

        # Also check the concrete adapter's declared evaluator_id if exposed.
        adapter_declared_id = getattr(adapter, "evaluator_id", None)
        if isinstance(adapter_declared_id, str):
            try:
                assert_independent_evaluator(adapter_declared_id, candidate_authors)
            except EvaluatorIdentityError as exc:
                return _reject(
                    ctx,
                    reason=str(exc),
                    error_code="producer_evaluator_collision",
                    extra_events=(_denied_event(adapter_declared_id, str(exc), exc.candidate_id),),
                )

        criteria_rev = (
            int(params["criteria_revision"])
            if params.get("criteria_revision") is not None
            else (proj.control.approved_objective_revision or 1)
        )

        # Deterministic authoritative decision evaluation path (usage: 'both' | 'decision_only').
        if is_deterministic and cfg_entry is not None:
            usage = str(cfg_entry.get("usage", "")).strip()
            if usage not in {"both", "decision_only"}:
                return _reject(
                    ctx,
                    reason=f"Evaluator '{evaluator_id}' usage='{usage}' does not allow decisions",
                    error_code="evaluator_usage_mismatch",
                )
            approved_rev = proj.control.approved_objective_revision or 1
            if params.get("criteria_revision") is not None and criteria_rev != approved_rev:
                return _reject(
                    ctx,
                    reason=(
                        f"criteria_revision mismatch: requested {criteria_rev}, "
                        f"approved is {approved_rev}"
                    ),
                    error_code="criteria_revision_mismatch",
                )
            if not target_cids:
                return _reject(
                    ctx,
                    reason="Deterministic decision evaluation requires at least one candidate",
                    error_code="empty_decision_targets",
                )
            # At most one pending deterministic decision evaluation per run.
            for pend_id, pend_req in proj.evaluation.requests.items():
                if (
                    pend_req.get("status") == "pending"
                    and pend_req.get("evaluator_id") == evaluator_id
                ):
                    return _reject(
                        ctx,
                        reason=f"Decision evaluation '{pend_id}' is already pending",
                        error_code="evaluation_busy",
                    )

            targets: dict[str, dict[str, Any]] = {}
            revision_publishers: dict[str, str] = {}
            for cid in target_cids:
                cand = proj.candidates.candidates[cid]
                rev_entry = _exact_revision_entry(cand, cand.current_revision)
                exact_commit: str | None = None
                exact_tree_id: str | None = None
                published_by = cand.author_id
                if rev_entry is not None:
                    raw_tc = rev_entry.get("tree_commit")
                    exact_commit = str(raw_tc) if raw_tc else None
                    raw_tid = rev_entry.get("tree_id")
                    exact_tree_id = str(raw_tid) if raw_tid else None
                    actor_info = rev_entry.get("actor")
                    if isinstance(actor_info, Mapping) and actor_info.get("id"):
                        published_by = str(actor_info["id"])
                if not exact_commit:
                    return _reject(
                        ctx,
                        reason=(
                            f"Candidate '{cid}' revision {cand.current_revision} has no pinned "
                            "tree_commit; unbound artifacts cannot qualify for decision gates"
                        ),
                        error_code="unbound_candidate_artifact",
                    )
                revision_publishers[cid] = published_by
                targets[cid] = {
                    "subject_kind": "candidate",
                    "revision": cand.current_revision,
                    "author_id": cand.author_id,
                    "published_by": published_by,
                    "tree_id": exact_tree_id,
                    "tree_commit": exact_commit,
                }

            try:
                assert_independent_evaluator(
                    evaluator_id,
                    candidate_authors,
                    roster_ids=tuple(proj.roster.agents.keys()),
                    revision_publishers=revision_publishers,
                )
            except EvaluatorIdentityError as exc:
                return _reject(
                    ctx,
                    reason=str(exc),
                    error_code="producer_evaluator_collision",
                    extra_events=(_denied_event(evaluator_id, str(exc), exc.candidate_id),),
                )

            profile_dict = copy.deepcopy(dict(cfg_entry.get("profile", {})))
            spec_digest = str(cfg_entry.get("spec_digest") or profile_dict.get("spec_digest") or "")
            phase = str(
                proj.run_state.interaction_protocol
                or (proj.control.phases[-1].phase_id if proj.control.phases else "")
            )
            binding = {
                "purpose": "decision",
                "scope": "artifact",
                "evaluator_id": evaluator_id,
                "evaluator_version": str(getattr(adapter, "version", "1.0.0")),
                "criteria_revision": criteria_rev,
                "spec_digest": spec_digest,
                "phase": phase,
                "base_sha": proj.workspace.base_sha,
                "targets": targets,
                "profile": profile_dict,
            }
            binding_digest = _canonical_digest(binding)
            eval_id = self._next_eval_id(run_id, existing_ids=list(proj.evaluation.requests.keys()))
            det_payload: dict[str, Any] = {
                "eval_id": str(eval_id),
                "category": "artifact",
                "evaluator_id": evaluator_id,
                "criteria_revision": criteria_rev,
                "candidate_ids": target_cids,
                "candidate_revisions": candidate_revisions,
                "candidate_authors": candidate_authors,
                "spec_digest": spec_digest,
                "binding_digest": binding_digest,
                "phase": phase,
                "binding": binding,
            }
            clean_ctx = self._clean_room_contexts.get(run_id)
            job_payload: dict[str, Any] = {
                "eval_id": str(eval_id),
                "purpose": "decision",
                "category": "artifact",
                "evaluator_id": evaluator_id,
                "evaluator_version": str(getattr(adapter, "version", "1.0.0")),
                "criteria_revision": criteria_rev,
                "candidate_ids": target_cids,
                "candidate_revisions": candidate_revisions,
                "candidate_authors": candidate_authors,
                "base_dir": clean_ctx.base_dir if clean_ctx is not None else None,
                "candidate_dirs": dict(clean_ctx.candidate_dirs) if clean_ctx is not None else {},
                "allowed_paths": list(clean_ctx.allowed_paths) if clean_ctx is not None else [],
                "protected_paths": list(
                    clean_ctx.protected_paths if clean_ctx is not None else DEFAULT_PROTECTED_PATHS
                ),
                "timeout_seconds": _effective_timeout_seconds(clean_ctx, profile_dict),
                "at_seq": proj.at_seq + 1,
                "binding_digest": binding_digest,
                "metadata": {"deterministic_binding": binding},
            }
            pending_effects: tuple[PendingEffectSpec, ...] = ()
            if self._coordinator is not None and self._auto_execute:
                pending_effects = (
                    PendingEffectSpec(
                        kind=EFFECT_KIND_EVALUATE,
                        target_id=str(eval_id),
                        payload=job_payload,
                        supports_dedup=True,
                    ),
                )
            return HandlerOutput(
                events=(EmittedEvent(event_type="evaluation.requested", payload=det_payload),),
                pending_effects=pending_effects,
                result=dict(det_payload),
            )

        eval_id = self._next_eval_id(run_id, existing_ids=list(proj.evaluation.requests.keys()))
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

    # ------------------------------------------------------------------ evaluation.completed

    def _handle_completed(self, ctx: CommandContext) -> HandlerOutput:
        run_id = ctx.envelope.run_id
        proj = (
            ctx.projections
            if ctx.projections is not None
            else self._bus.state_store.projections(run_id)
        )
        params = ctx.envelope.params
        eval_id = str(params["eval_id"])
        purpose = str(params.get("purpose", ""))

        is_checkpoint = (
            purpose == "checkpoint"
            or eval_id in proj.evaluation.pending_checkpoints
            or eval_id in proj.evaluation.checkpoints
        )
        if is_checkpoint:
            return self._handle_checkpoint_completed(ctx, proj, eval_id)

        req_rec = proj.evaluation.requests.get(eval_id)
        if req_rec is not None and req_rec.get("binding_digest"):
            return self._handle_deterministic_decision_completed(ctx, proj, eval_id, req_rec)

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
        artifact_dict = (
            copy.deepcopy(dict(params["artifact"]))
            if isinstance(params.get("artifact"), Mapping)
            else None
        )
        if isinstance(params.get("protected_path_violations"), Mapping):
            ppv = copy.deepcopy(dict(params["protected_path_violations"]))
            payload["protected_path_violations"] = ppv
            if artifact_dict is None:
                artifact_dict = {}
            artifact_dict.setdefault("protected_path_violations", ppv)
        if artifact_dict is not None:
            payload["artifact"] = artifact_dict
        if params.get("process") is not None:
            payload["process"] = copy.deepcopy(dict(params["process"]))
        if params.get("recommended_action") is not None:
            payload["recommended_action"] = str(params["recommended_action"])
        if params.get("spec_digest") is not None:
            payload["spec_digest"] = str(params["spec_digest"])
        if params.get("binding_digest") is not None:
            payload["binding_digest"] = str(params["binding_digest"])

        return HandlerOutput(
            events=(EmittedEvent(event_type="evaluation.completed", payload=payload),),
            result=dict(payload),
        )

    def _handle_deterministic_decision_completed(
        self,
        ctx: CommandContext,
        proj: RunProjectionSet,
        eval_id: str,
        req_rec: Mapping[str, Any],
    ) -> HandlerOutput:
        """Double applicability check at completion for authoritative deterministic evaluations."""
        params = ctx.envelope.params
        if str(req_rec.get("status", "")) != "pending":
            return _reject(
                ctx,
                reason=(
                    f"Decision evaluation '{eval_id}' is already closed ({req_rec.get('status')})"
                ),
                error_code="duplicate_completion",
            )
        expected_digest = str(req_rec.get("binding_digest", ""))
        supplied_digest = str(params.get("binding_digest", ""))
        if expected_digest and supplied_digest != expected_digest:
            return _reject(
                ctx,
                reason=f"Decision evaluation '{eval_id}' binding_digest mismatch",
                error_code="binding_digest_mismatch",
            )

        evaluator_id = str(req_rec["evaluator_id"])
        cand_revs = {
            str(k): int(v) for k, v in dict(req_rec.get("candidate_revisions", {})).items()
        }
        cand_authors = {
            str(k): str(v) for k, v in dict(req_rec.get("candidate_authors", {})).items()
        }
        rev_publishers: dict[str, str] = {}
        binding = req_rec.get("binding")
        if isinstance(binding, Mapping) and isinstance(binding.get("targets"), Mapping):
            for cid, tinfo in binding["targets"].items():
                if isinstance(tinfo, Mapping) and tinfo.get("published_by"):
                    rev_publishers[str(cid)] = str(tinfo["published_by"])

        try:
            assert_independent_evaluator(
                evaluator_id,
                cand_authors,
                roster_ids=tuple(proj.roster.agents.keys()),
                revision_publishers=rev_publishers,
            )
        except EvaluatorIdentityError as exc:
            return _reject(
                ctx,
                reason=str(exc),
                error_code="producer_evaluator_collision",
            )

        adapter = self._evaluators.get(evaluator_id)
        evaluator_version = str(getattr(adapter, "version", "1.0.0"))
        criteria_rev = int(req_rec.get("criteria_revision", 1))
        spec_digest = str(req_rec.get("spec_digest", ""))
        req_phase = str(req_rec.get("phase", ""))

        # 1. Check supersession: revision, criteria, profile spec_digest, or phase changed!
        superseded_reason: str | None = None
        for cid, eval_rev in sorted(cand_revs.items()):
            live_cand = proj.candidates.candidates.get(cid)
            if live_cand is None or live_cand.current_revision != eval_rev:
                superseded_reason = (
                    f"Candidate '{cid}' revision changed from {eval_rev} to "
                    f"{live_cand.current_revision if live_cand is not None else 'missing'}"
                )
                break
        if superseded_reason is None:
            current_criteria = proj.control.approved_objective_revision or 1
            if current_criteria != criteria_rev:
                superseded_reason = (
                    f"Criteria revision changed from {criteria_rev} to {current_criteria}"
                )
        if superseded_reason is None:
            _cfg_eid, current_spec = configured_deterministic_decision_binding(
                proj.evaluation.evaluators
            )
            if current_spec != spec_digest:
                superseded_reason = "Deterministic evaluator profile changed while evaluation ran"
        if superseded_reason is None and req_phase:
            current_phase = str(
                proj.run_state.interaction_protocol
                or (proj.control.phases[-1].phase_id if proj.control.phases else "")
            )
            if current_phase != req_phase:
                superseded_reason = f"Phase changed from '{req_phase}' to '{current_phase}'"

        if superseded_reason is not None:
            sup_payload: dict[str, Any] = {
                "eval_id": eval_id,
                "category": str(params.get("category", "artifact")),
                "at_seq": int(params.get("at_seq", req_rec.get("requested_at_seq", 0))),
                "evaluator_id": evaluator_id,
                "evaluator_version": evaluator_version,
                "criteria_revision": criteria_rev,
                "spec_digest": spec_digest,
                "binding_digest": expected_digest,
                "reason": superseded_reason,
            }
            return HandlerOutput(
                events=(EmittedEvent(event_type="evaluation.superseded", payload=sup_payload),),
                result=dict(sup_payload),
            )

        # 2. Check infrastructure failure, timeout, incomplete batch, or unpinned provenance!
        artifact_dict = (
            copy.deepcopy(dict(params["artifact"]))
            if isinstance(params.get("artifact"), Mapping)
            else {}
        )
        verdicts_map = artifact_dict.get("verdicts")
        prov_map = artifact_dict.get("provenance")
        fail_reason: str | None = None
        if params.get("error") is not None or str(params.get("outcome", "")) in {
            "error",
            "failed",
        }:
            raw_err = params.get("error")
            fail_reason = (
                str(raw_err.get("message", "evaluation_error"))
                if isinstance(raw_err, Mapping)
                else "evaluation_error"
            )
        elif isinstance(verdicts_map, Mapping):
            for cid in sorted(cand_revs):
                v = str(verdicts_map.get(cid, ""))
                if v in {"error", "incomplete", ""}:
                    fail_reason = (
                        f"Candidate '{cid}' assessment incomplete or errored (verdict={v!r})"
                    )
                    break
        if fail_reason is None and isinstance(prov_map, Mapping):
            for cid in sorted(cand_revs):
                p = str(prov_map.get(cid, ""))
                if p in {"unpinned_workdir", "unbound", "security_rejected"}:
                    fail_reason = (
                        f"Candidate '{cid}' provenance '{p}' is not eligible for decisions"
                    )
                    break

        if fail_reason is not None:
            fail_payload: dict[str, Any] = {
                "eval_id": eval_id,
                "category": str(params.get("category", "artifact")),
                "at_seq": int(params.get("at_seq", req_rec.get("requested_at_seq", 0))),
                "evaluator_id": evaluator_id,
                "evaluator_version": evaluator_version,
                "criteria_revision": criteria_rev,
                "spec_digest": spec_digest,
                "binding_digest": expected_digest,
                "reason": fail_reason,
            }
            if isinstance(params.get("error"), Mapping):
                fail_payload["error"] = copy.deepcopy(dict(params["error"]))
            return HandlerOutput(
                events=(EmittedEvent(event_type="evaluation.failed", payload=fail_payload),),
                result=dict(fail_payload),
            )

        # 3. Complete valid batch (may contain genuine check failures so policy can react).
        comp_payload: dict[str, Any] = {
            "eval_id": eval_id,
            "category": str(params.get("category", "artifact")),
            "at_seq": int(params.get("at_seq", req_rec.get("requested_at_seq", 0))),
            "evaluator_id": evaluator_id,
            "evaluator_version": evaluator_version,
            "criteria_revision": criteria_rev,
            "candidate_revisions": cand_revs,
            "spec_digest": spec_digest,
            "binding_digest": expected_digest,
            "artifact": artifact_dict,
            "stale": False,
        }
        if isinstance(params.get("protected_path_violations"), Mapping):
            ppv = copy.deepcopy(dict(params["protected_path_violations"]))
            comp_payload["protected_path_violations"] = ppv
            artifact_dict.setdefault("protected_path_violations", ppv)
        if isinstance(params.get("process"), Mapping):
            comp_payload["process"] = copy.deepcopy(dict(params["process"]))
        return HandlerOutput(
            events=(EmittedEvent(event_type="evaluation.completed", payload=comp_payload),),
            result=dict(comp_payload),
        )

    def _handle_checkpoint_completed(
        self,
        ctx: CommandContext,
        proj: RunProjectionSet,
        eval_id: str,
    ) -> HandlerOutput:
        params = ctx.envelope.params
        if eval_id in proj.evaluation.checkpoints:
            return _reject(
                ctx,
                reason=f"Checkpoint '{eval_id}' already completed (duplicate delivery ignored)",
                error_code="duplicate_completion",
            )
        pending = proj.evaluation.pending_checkpoints.get(eval_id)
        if pending is None:
            return _reject(
                ctx,
                reason=f"No pending checkpoint found with eval_id '{eval_id}'",
                error_code="unknown_pending_checkpoint",
            )
        expected_digest = str(pending.get("binding_digest", ""))
        supplied_digest = str(params.get("binding_digest", ""))
        if expected_digest and supplied_digest != expected_digest:
            return _reject(
                ctx,
                reason=f"Checkpoint '{eval_id}' binding_digest mismatch",
                error_code="binding_digest_mismatch",
            )

        evaluator_id = str(pending["evaluator_id"])
        producers: dict[str, str] = {aid: aid for aid in proj.roster.agents}
        for k, v in dict(pending.get("candidate_authors", {})).items():
            producers[str(k)] = str(v)
        binding = pending.get("binding")
        if isinstance(binding, Mapping) and isinstance(binding.get("targets"), Mapping):
            for cid, tinfo in binding["targets"].items():
                if isinstance(tinfo, Mapping) and tinfo.get("published_by"):
                    producers[f"{cid}:publisher"] = str(tinfo["published_by"])
        try:
            assert_independent_evaluator(evaluator_id, producers)
        except EvaluatorIdentityError as exc:
            return _reject(
                ctx,
                reason=str(exc),
                error_code="producer_evaluator_collision",
            )

        adapter = self._evaluators.get(evaluator_id)
        evaluator_version = str(getattr(adapter, "version", "1.0.0"))
        cp_body: dict[str, Any] = (
            copy.deepcopy(dict(params["checkpoint"]))
            if isinstance(params.get("checkpoint"), Mapping)
            else {}
        )
        if (
            isinstance(params.get("process"), Mapping)
            and "run_report" not in cp_body
            and "run_report" in params["process"]
        ):
            cp_body["run_report"] = copy.deepcopy(params["process"]["run_report"])
        if isinstance(params.get("artifact"), Mapping):
            art = params["artifact"]
            for key in (
                "progress",
                "reports",
                "findings",
                "verdicts",
                "metrics",
                "scores",
                "protected_path_violations",
                "input_digests",
                "verification_keys",
                "provenance",
            ):
                if key in art and key not in cp_body:
                    cp_body[key] = copy.deepcopy(art[key])
        if pending.get("run_facts") is not None and "run_facts" not in cp_body:
            cp_body["run_facts"] = copy.deepcopy(dict(pending["run_facts"]))

        raw_outcome = params.get("outcome")
        if isinstance(raw_outcome, str) and raw_outcome in {
            "complete",
            "partial",
            "waiting",
            "error",
            "cancelled",
        }:
            status = raw_outcome
        elif params.get("error") is not None:
            status = "error"
        elif isinstance(cp_body.get("progress"), Mapping) and cp_body["progress"].get("status"):
            status = str(cp_body["progress"]["status"])
        elif isinstance(cp_body.get("run_report"), Mapping):
            rr_verdict = str(cp_body["run_report"].get("verdict", "pass"))
            status = "error" if rr_verdict == "error" else "complete"
        else:
            status = "complete"

        req_seq = int(pending.get("requested_at_seq", params.get("at_seq", 0)))
        payload: dict[str, Any] = {
            "eval_id": eval_id,
            "status": status,
            "at_seq": int(params.get("at_seq", req_seq)),
            "requested_at_seq": req_seq,
            "through_seq": int(pending.get("through_seq", max(0, req_seq - 1))),
            "evaluator_id": evaluator_id,
            "evaluator_version": evaluator_version,
            "criteria_revision": int(pending.get("criteria_revision", 1)),
            "spec_digest": str(pending.get("spec_digest") or params.get("spec_digest") or ""),
            "binding_digest": expected_digest,
            "candidate_revisions": dict(pending.get("candidate_revisions", {})),
            "checkpoint": cp_body,
        }
        if params.get("error") is not None:
            payload["error"] = copy.deepcopy(dict(params["error"]))
        if params.get("telemetry") is not None:
            payload["telemetry"] = copy.deepcopy(dict(params["telemetry"]))

        return HandlerOutput(
            events=(EmittedEvent(event_type="evaluation.checkpoint.completed", payload=payload),),
            result=dict(payload),
        )

    # ------------------------------------------------------------------ evaluation.show

    def _load_private_findings(
        self,
        run_id: RunId,
        eval_id: str,
        actor: Actor,
    ) -> dict[str, Any] | None:
        """Strictly gate `eval_private/*` blobs to `USER` and `OPERATOR` principals only."""
        if actor.kind not in _OPERATOR_READ_ACTORS or self._storage is None:
            return None
        try:
            raw = self._storage.load_blob(run_id, f"{_PRIVATE_BLOB_PREFIX}/{eval_id}.json")
            decoded = json.loads(raw.decode("utf-8"))
            return dict(decoded) if isinstance(decoded, Mapping) else None
        except (BlobNotFoundError, ValueError, UnicodeDecodeError):
            return None

    def _handle_show(self, ctx: CommandContext) -> HandlerOutput:
        run_id = ctx.envelope.run_id
        proj = (
            ctx.projections
            if ctx.projections is not None
            else self._bus.state_store.projections(run_id)
        )
        actor = ctx.envelope.actor
        raw_eid = ctx.envelope.params.get("eval_id")
        if raw_eid is not None:
            eid = str(raw_eid)
            # 1. Completed decision result
            rec = proj.evaluation.results.get(eid)
            if rec is not None:
                res_dict = copy.deepcopy(dict(rec))
                priv = self._load_private_findings(run_id, eid, actor)
                if priv is not None:
                    res_dict["private_findings"] = priv.get("subjects", {})
                return HandlerOutput(
                    events=(),
                    result={
                        "eval_id": eid,
                        "purpose": "decision",
                        "status": str(rec.get("status", "completed")),
                        "result": res_dict,
                    },
                )
            # 2. Completed checkpoint
            cp_rec = proj.evaluation.checkpoints.get(eid)
            if cp_rec is not None:
                annotated = _annotate_live_staleness(cp_rec, proj)
                delta = _compute_checkpoint_delta(annotated, proj)
                if delta is not None:
                    annotated["delta"] = delta
                priv = self._load_private_findings(run_id, eid, actor)
                if priv is not None:
                    annotated["private_findings"] = priv.get("subjects", {})
                return HandlerOutput(
                    events=(),
                    result={
                        "eval_id": eid,
                        "purpose": "checkpoint",
                        "status": str(annotated.get("status", "complete")),
                        "result": annotated,
                    },
                )
            # 3. Pending checkpoint
            pend_cp = proj.evaluation.pending_checkpoints.get(eid)
            if pend_cp is not None:
                return HandlerOutput(
                    events=(),
                    result={
                        "eval_id": eid,
                        "purpose": "checkpoint",
                        "status": "pending",
                        "result": copy.deepcopy(dict(pend_cp)),
                    },
                )
            # 4. Pending / failed / superseded decision request
            req_rec = proj.evaluation.requests.get(eid)
            if req_rec is not None:
                return HandlerOutput(
                    events=(),
                    result={
                        "eval_id": eid,
                        "purpose": "decision",
                        "status": str(req_rec.get("status", "pending")),
                        "result": copy.deepcopy(dict(req_rec)),
                    },
                )
            return HandlerOutput(
                events=(),
                result={"eval_id": eid, "result": None},
            )

        annotated_cps = {
            k: _annotate_live_staleness(v, proj) for k, v in proj.evaluation.checkpoints.items()
        }
        return HandlerOutput(
            events=(),
            result={
                "latest_eval_id": proj.evaluation.latest_eval_id,
                "results": {k: copy.deepcopy(dict(v)) for k, v in proj.evaluation.results.items()},
                "evaluators": [copy.deepcopy(dict(e)) for e in proj.evaluation.evaluators],
                "latest_checkpoint_id": proj.evaluation.latest_checkpoint_id,
                "checkpoints": annotated_cps,
                "pending_checkpoints": {
                    k: copy.deepcopy(dict(v))
                    for k, v in proj.evaluation.pending_checkpoints.items()
                },
            },
        )

    # ------------------------------------------------------------------ completion & execution

    def submit_completion(self, comp: EvaluationCompletion) -> None:
        """Submit one finished worker result serially back onto CommandBus as evaluator_service."""
        env_id, cmd_id = self._next_cmd_ids(comp.run_id, "evalcomp")
        comp_params: dict[str, Any] = {
            "eval_id": str(comp.eval_id),
            "category": comp.category,
            "at_seq": comp.at_seq,
            "purpose": comp.purpose,
            "binding_digest": comp.binding_digest,
        }
        if comp.error is not None:
            comp_params["outcome"] = (
                "cancelled" if comp.error.get("code") == "cancelled" else "error"
            )
            comp_params["error"] = copy.deepcopy(dict(comp.error))
            comp_params["artifact"] = {}
            comp_params["process"] = {}
        elif comp.result is not None:
            res = comp.result
            comp_params["artifact"] = copy.deepcopy(dict(res.artifact))
            comp_params["process"] = copy.deepcopy(dict(res.process))
            if res.recommended_action is not None:
                comp_params["recommended_action"] = res.recommended_action
            if res.protected_path_violations:
                comp_params["protected_path_violations"] = {
                    k: list(v) for k, v in res.protected_path_violations.items()
                }
            if isinstance(res.artifact.get("telemetry"), Mapping):
                comp_params["telemetry"] = copy.deepcopy(dict(res.artifact["telemetry"]))
            if isinstance(res.artifact.get("spec_digest"), str):
                comp_params["spec_digest"] = res.artifact["spec_digest"]
            elif isinstance(res.process.get("spec_digest"), str):
                comp_params["spec_digest"] = res.process["spec_digest"]

        self._bus.dispatch(
            Envelope(
                envelope_id=env_id,
                command_id=cmd_id,
                run_id=comp.run_id,
                actor=self._service_actor,
                mode=PrimitiveMode.COMMAND,
                primitive="evaluation.completed",
                params=comp_params,
                cause=comp.cause_event_id,
            )
        )

    def resume_pending(self, run_id: RunId) -> tuple[str, ...]:
        """Layer B crash recovery: requeue unfinished checkpoints for a surviving active run."""
        if self._coordinator is None:
            return ()
        proj = self._bus.state_store.projections(run_id)
        if proj.run_state.status not in _ACTIVE_CHECKPOINT_STATUSES:
            return ()
        resumed: list[str] = []
        clean_ctx = self._clean_room_contexts.get(run_id)
        for eval_id, pending in sorted(proj.evaluation.pending_checkpoints.items()):
            binding = pending.get("binding")
            if not isinstance(binding, Mapping):
                continue
            job_payload: dict[str, Any] = {
                "eval_id": str(eval_id),
                "purpose": "checkpoint",
                "category": "process" if binding.get("scope") == "run" else "artifact",
                "evaluator_id": str(pending["evaluator_id"]),
                "evaluator_version": str(binding.get("evaluator_version", "1.0.0")),
                "criteria_revision": int(pending.get("criteria_revision", 1)),
                "candidate_ids": list(pending.get("candidate_ids", ())),
                "candidate_revisions": dict(pending.get("candidate_revisions", {})),
                "candidate_authors": dict(pending.get("candidate_authors", {})),
                "base_dir": clean_ctx.base_dir if clean_ctx is not None else None,
                "candidate_dirs": dict(clean_ctx.candidate_dirs) if clean_ctx is not None else {},
                "allowed_paths": list(clean_ctx.allowed_paths) if clean_ctx is not None else [],
                "protected_paths": list(
                    clean_ctx.protected_paths if clean_ctx is not None else DEFAULT_PROTECTED_PATHS
                ),
                "timeout_seconds": _effective_timeout_seconds(
                    clean_ctx,
                    binding.get("profile") if isinstance(binding.get("profile"), Mapping) else None,
                ),
                "at_seq": int(pending.get("requested_at_seq", 0)),
                "binding_digest": str(pending.get("binding_digest", "")),
                "metadata": {"deterministic_binding": copy.deepcopy(dict(binding))},
            }
            if self._coordinator.enqueue_payload(run_id, job_payload):
                resumed.append(str(eval_id))
        for eval_id, req in sorted(proj.evaluation.requests.items()):
            if req.get("status") != "pending":
                continue
            binding = req.get("binding")
            if not isinstance(binding, Mapping):
                continue
            job_payload = {
                "eval_id": str(eval_id),
                "purpose": "decision",
                "category": "artifact",
                "evaluator_id": str(req["evaluator_id"]),
                "evaluator_version": str(binding.get("evaluator_version", "1.0.0")),
                "criteria_revision": int(req.get("criteria_revision", 1)),
                "candidate_ids": list(req.get("candidate_ids", ())),
                "candidate_revisions": dict(req.get("candidate_revisions", {})),
                "candidate_authors": dict(req.get("candidate_authors", {})),
                "base_dir": clean_ctx.base_dir if clean_ctx is not None else None,
                "candidate_dirs": dict(clean_ctx.candidate_dirs) if clean_ctx is not None else {},
                "allowed_paths": list(clean_ctx.allowed_paths) if clean_ctx is not None else [],
                "protected_paths": list(
                    clean_ctx.protected_paths if clean_ctx is not None else DEFAULT_PROTECTED_PATHS
                ),
                "timeout_seconds": _effective_timeout_seconds(
                    clean_ctx,
                    binding.get("profile") if isinstance(binding.get("profile"), Mapping) else None,
                ),
                "at_seq": int(req.get("requested_at_seq", 0)),
                "binding_digest": str(req.get("binding_digest", "")),
                "metadata": {"deterministic_binding": copy.deepcopy(dict(binding))},
            }
            if self._coordinator.enqueue_payload(run_id, job_payload):
                resumed.append(str(eval_id))
        return tuple(resumed)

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
        if result.protected_path_violations:
            comp_params["protected_path_violations"] = {
                k: list(v) for k, v in result.protected_path_violations.items()
            }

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

    def _execute_deterministic_decision_inline(self, event: Event) -> None:
        """Fallback inline runner for deterministic decision jobs without a coordinator."""
        run_id = event.run_id
        payload = event.payload
        eval_id = EvalId(str(payload["eval_id"]))
        evaluator_id = str(payload["evaluator_id"])
        adapter = self._evaluators.get(evaluator_id)
        binding = payload.get("binding")
        binding_digest = str(payload.get("binding_digest", ""))
        if adapter is None or not isinstance(binding, Mapping):
            return
        clean_ctx = self._clean_room_contexts.get(run_id)
        req = EvaluationRequest(
            eval_id=eval_id,
            run_id=run_id,
            category="artifact",
            candidate_ids=tuple(CandidateId(str(c)) for c in payload.get("candidate_ids", ())),
            criteria_revision=int(payload.get("criteria_revision", 1)),
            metadata={"deterministic_binding": copy.deepcopy(dict(binding))},
            evaluator_id=evaluator_id,
            evaluator_version=str(getattr(adapter, "version", "1.0.0")),
            candidate_revisions={
                str(k): int(v) for k, v in dict(payload.get("candidate_revisions", {})).items()
            },
            candidate_authors={
                str(k): str(v) for k, v in dict(payload.get("candidate_authors", {})).items()
            },
            base_dir=clean_ctx.base_dir if clean_ctx is not None else None,
            candidate_dirs=dict(clean_ctx.candidate_dirs) if clean_ctx is not None else {},
            allowed_paths=clean_ctx.allowed_paths if clean_ctx is not None else (),
            protected_paths=(
                clean_ctx.protected_paths if clean_ctx is not None else DEFAULT_PROTECTED_PATHS
            ),
            timeout_seconds=_effective_timeout_seconds(
                clean_ctx,
                binding.get("profile") if isinstance(binding.get("profile"), Mapping) else None,
            ),
            at_seq=event.seq,
        )
        try:
            res = adapter.evaluate(req)
            comp = EvaluationCompletion(
                run_id=run_id,
                eval_id=eval_id,
                purpose="decision",
                binding_digest=binding_digest,
                evaluator_id=evaluator_id,
                category=res.category,
                at_seq=res.at_seq,
                result=res,
                cause_event_id=event.event_id,
            )
        except Exception as exc:
            comp = EvaluationCompletion(
                run_id=run_id,
                eval_id=eval_id,
                purpose="decision",
                binding_digest=binding_digest,
                evaluator_id=evaluator_id,
                category="artifact",
                at_seq=req.at_seq,
                error={"code": "worker_error", "message": f"{type(exc).__name__}: {exc}"},
                cause_event_id=event.event_id,
            )
        self.submit_completion(comp)

    def _execute_checkpoint_inline(self, event: Event) -> None:
        """Fallback inline execution only when no `EvaluationCoordinator` is wired."""
        run_id = event.run_id
        payload = event.payload
        eval_id = EvalId(str(payload["eval_id"]))
        evaluator_id = str(payload["evaluator_id"])
        adapter = self._evaluators.get(evaluator_id)
        binding = payload.get("binding")
        binding_digest = str(payload.get("binding_digest", ""))
        if adapter is None or not isinstance(binding, Mapping):
            return
        clean_ctx = self._clean_room_contexts.get(run_id)
        req = EvaluationRequest(
            eval_id=eval_id,
            run_id=run_id,
            category="process" if binding.get("scope") == "run" else "artifact",
            candidate_ids=tuple(CandidateId(str(c)) for c in payload.get("candidate_ids", ())),
            criteria_revision=int(payload.get("criteria_revision", 1)),
            metadata={"deterministic_binding": copy.deepcopy(dict(binding))},
            evaluator_id=evaluator_id,
            evaluator_version=str(getattr(adapter, "version", "1.0.0")),
            candidate_revisions={
                str(k): int(v) for k, v in dict(payload.get("candidate_revisions", {})).items()
            },
            candidate_authors={
                str(k): str(v) for k, v in dict(payload.get("candidate_authors", {})).items()
            },
            base_dir=clean_ctx.base_dir if clean_ctx is not None else None,
            candidate_dirs=dict(clean_ctx.candidate_dirs) if clean_ctx is not None else {},
            allowed_paths=clean_ctx.allowed_paths if clean_ctx is not None else (),
            protected_paths=(
                clean_ctx.protected_paths if clean_ctx is not None else DEFAULT_PROTECTED_PATHS
            ),
            timeout_seconds=_effective_timeout_seconds(
                clean_ctx,
                binding.get("profile") if isinstance(binding.get("profile"), Mapping) else None,
            ),
            at_seq=event.seq,
        )
        try:
            res = adapter.evaluate(req)
            comp = EvaluationCompletion(
                run_id=run_id,
                eval_id=eval_id,
                purpose="checkpoint",
                binding_digest=binding_digest,
                evaluator_id=evaluator_id,
                category=res.category,
                at_seq=res.at_seq,
                result=res,
                cause_event_id=event.event_id,
            )
        except Exception as exc:
            comp = EvaluationCompletion(
                run_id=run_id,
                eval_id=eval_id,
                purpose="checkpoint",
                binding_digest=binding_digest,
                evaluator_id=evaluator_id,
                category=req.category,
                at_seq=req.at_seq,
                error={"code": "worker_error", "message": f"{type(exc).__name__}: {exc}"},
                cause_event_id=event.event_id,
            )
        self.submit_completion(comp)

    def _on_event(self, event: Event) -> None:
        if event.type == "run.terminated":
            if self._coordinator is not None:
                self._coordinator.cancel_run(event.run_id)
            return
        if not self._auto_execute:
            return
        if event.type == "evaluation.requested":
            if isinstance(event.payload.get("binding"), Mapping):
                # Deterministic decision jobs run via PendingEffectSpec("evaluation.execute").
                if self._coordinator is None:
                    self._execute_deterministic_decision_inline(event)
            else:
                self.execute_request_event(event)
        elif event.type == "evaluation.checkpoint.requested" and self._coordinator is None:
            # With a coordinator attached, PendingEffectSpec("evaluation.execute") drives execution.
            self._execute_checkpoint_inline(event)


__all__ = ["CleanRoomContext", "EvaluationGateway"]
