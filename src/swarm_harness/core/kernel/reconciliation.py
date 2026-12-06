"""Startup crash recovery and pending-effect reconciliation (M2-T5, arch §8.5)."""

from __future__ import annotations

from swarm_harness.core.domain import (
    AmbiguousDelivery,
    EffectDispatcher,
    ExternalTargetState,
    LogRepairable,
    PendingEffect,
    PendingEffectStatus,
    ReconciliationProbe,
    ReconciliationReport,
    RunId,
    StoragePort,
)
from swarm_harness.core.kernel.projections import load_projection_set
from swarm_harness.core.kernel.replay import ReplayEngine


class RestartReconciler:
    """Reconciles storage logs, projections, and pending launches/jobs on daemon startup.

    Rules (arch_summary.md §8.5):
    - Repair any truncated or lagging `events.jsonl` against committed SQLite events.
    - Rebuild projections for any run whose persisted projections are missing or behind the log.
    - Reconcile pending launches and jobs using stable `target_id` / `effect_id` via
      `ReconciliationProbe` BEFORE retrying:
      * If target is already ACTIVE or COMPLETED -> mark COMPLETED without re-dispatching.
      * If effect never started dispatching (`PENDING`, `attempts == 0`) and target is NOT_FOUND
        -> dispatch once.
      * If effect was mid-dispatch (`DISPATCHING` or `attempts > 0`) and target is NOT_FOUND:
        - Retry ONLY when `effect.supports_dedup` is True.
        - Otherwise record `AMBIGUOUS` delivery and NEVER blindly resend.
      * If target state is UNKNOWN:
        - Retry ONLY when `effect.supports_dedup` is True.
        - Otherwise record `AMBIGUOUS` delivery and NEVER blindly resend.
    """

    def __init__(
        self,
        storage: StoragePort,
        *,
        probe: ReconciliationProbe | None = None,
        dispatcher: EffectDispatcher | None = None,
    ) -> None:
        self._storage = storage
        self._probe = probe
        self._dispatcher = dispatcher
        self._replay = ReplayEngine(storage)

    def _inspect_target(self, effect: PendingEffect) -> ExternalTargetState:
        if self._probe is None:
            return ExternalTargetState.UNKNOWN
        return self._probe.inspect(effect)

    def _try_dispatch(
        self,
        effect: PendingEffect,
        *,
        retried_completed: list[str],
        ambiguous_deliveries: list[AmbiguousDelivery],
        failed_effects: list[str],
    ) -> None:
        if self._dispatcher is None:
            return
        dispatched = self._storage.update_pending_effect(
            effect.run_id,
            effect.effect_id,
            status=PendingEffectStatus.DISPATCHING,
            attempts=effect.attempts + 1,
        )
        try:
            self._dispatcher.dispatch(dispatched)
        except Exception as exc:
            err = str(exc) or type(exc).__name__
            if effect.supports_dedup:
                self._storage.update_pending_effect(
                    effect.run_id,
                    effect.effect_id,
                    status=PendingEffectStatus.FAILED,
                    attempts=dispatched.attempts,
                    last_error=err,
                )
                failed_effects.append(effect.effect_id)
            else:
                self._storage.update_pending_effect(
                    effect.run_id,
                    effect.effect_id,
                    status=PendingEffectStatus.AMBIGUOUS,
                    attempts=dispatched.attempts,
                    last_error=err,
                )
                ambiguous_deliveries.append(
                    AmbiguousDelivery(
                        effect_id=effect.effect_id,
                        run_id=effect.run_id,
                        kind=effect.kind,
                        target_id=effect.target_id,
                        reason=f"dispatch_error_no_dedup: {err}",
                        attempts=dispatched.attempts,
                    )
                )
            return

        self._storage.update_pending_effect(
            effect.run_id,
            effect.effect_id,
            status=PendingEffectStatus.COMPLETED,
            attempts=dispatched.attempts,
        )
        retried_completed.append(effect.effect_id)

    def _record_ambiguous(
        self,
        effect: PendingEffect,
        *,
        reason: str,
        ambiguous_deliveries: list[AmbiguousDelivery],
    ) -> None:
        self._storage.update_pending_effect(
            effect.run_id,
            effect.effect_id,
            status=PendingEffectStatus.AMBIGUOUS,
            attempts=effect.attempts,
            last_error=reason,
        )
        ambiguous_deliveries.append(
            AmbiguousDelivery(
                effect_id=effect.effect_id,
                run_id=effect.run_id,
                kind=effect.kind,
                target_id=effect.target_id,
                reason=reason,
                attempts=effect.attempts,
            )
        )

    def reconcile(self, run_id: RunId | None = None) -> ReconciliationReport:
        """Reconcile storage logs, projections, and incomplete pending effects on startup."""
        if isinstance(self._storage, LogRepairable):
            self._storage.sync_events_jsonl(run_id)

        run_ids: tuple[RunId, ...] = (
            (run_id,) if run_id is not None else tuple(self._storage.list_runs())
        )
        projections_rebuilt: list[RunId] = []
        for rid in run_ids:
            last_seq = self._storage.last_seq(rid)
            if last_seq == 0:
                continue
            stored = load_projection_set(self._storage, rid)
            if stored is None or stored.at_seq != last_seq:
                self._replay.rebuild_projections(rid)
                projections_rebuilt.append(rid)

        incomplete = self._storage.load_pending_effects(
            run_id=run_id,
            statuses=(PendingEffectStatus.PENDING, PendingEffectStatus.DISPATCHING),
        )

        reconciled_completed: list[str] = []
        retried_completed: list[str] = []
        ambiguous_deliveries: list[AmbiguousDelivery] = []
        failed_effects: list[str] = []

        for effect in incomplete:
            observed = self._inspect_target(effect)

            if observed in {ExternalTargetState.ACTIVE, ExternalTargetState.COMPLETED}:
                self._storage.update_pending_effect(
                    effect.run_id,
                    effect.effect_id,
                    status=PendingEffectStatus.COMPLETED,
                    attempts=effect.attempts,
                )
                reconciled_completed.append(effect.effect_id)
                continue

            if (
                effect.status is PendingEffectStatus.PENDING
                and effect.attempts == 0
                and observed is ExternalTargetState.NOT_FOUND
            ):
                self._try_dispatch(
                    effect,
                    retried_completed=retried_completed,
                    ambiguous_deliveries=ambiguous_deliveries,
                    failed_effects=failed_effects,
                )
                continue

            if observed is ExternalTargetState.NOT_FOUND:
                if effect.supports_dedup:
                    self._try_dispatch(
                        effect,
                        retried_completed=retried_completed,
                        ambiguous_deliveries=ambiguous_deliveries,
                        failed_effects=failed_effects,
                    )
                else:
                    self._record_ambiguous(
                        effect,
                        reason="crash_during_non_dedup_dispatch",
                        ambiguous_deliveries=ambiguous_deliveries,
                    )
                continue

            # ExternalTargetState.UNKNOWN
            if effect.supports_dedup:
                self._try_dispatch(
                    effect,
                    retried_completed=retried_completed,
                    ambiguous_deliveries=ambiguous_deliveries,
                    failed_effects=failed_effects,
                )
            else:
                self._record_ambiguous(
                    effect,
                    reason="external_state_unknown_no_dedup",
                    ambiguous_deliveries=ambiguous_deliveries,
                )

        return ReconciliationReport(
            runs_checked=run_ids,
            projections_rebuilt=tuple(projections_rebuilt),
            reconciled_completed=tuple(reconciled_completed),
            retried_completed=tuple(retried_completed),
            ambiguous_deliveries=tuple(ambiguous_deliveries),
            failed_effects=tuple(failed_effects),
        )


__all__ = ["RestartReconciler"]
