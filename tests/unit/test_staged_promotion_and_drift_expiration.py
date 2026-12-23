"""M16 unit tests: 4-stage promotion state machine, negative memory, canary routing & drift."""

from __future__ import annotations

from pathlib import Path

import pytest

from swarmh.adapters.harness_agy import AgyHarnessDriver
from swarmh.adapters.storage_memory import InMemoryLedgerAdapter
from swarmh.core.daemon.serve import LocalSwarmd
from swarmh.core.domain import (
    BUILTIN_DEFAULT_GENOME_ID,
    AdviceRequest,
    GenomeLayers,
    PhaseSpec,
    ProvenEnvironment,
    RunId,
    RunLedgerEntry,
    RunRow,
    SwarmGenome,
    TrajectoryLayer,
)
from swarmh.core.learning import (
    STAGE_CANARY,
    STAGE_FORK_ANCHOR_VERIFIED,
    STAGE_HYPOTHESIS,
    STAGE_PROMOTED_DEFAULT,
    STAGE_REJECTED,
    STAGE_ROLLED_BACK,
    STAGE_SUPERSEDED,
    GenomeLifecycleManager,
    InvalidPromotionTransitionError,
    LiveDriftConfig,
    MetaTrialOutcome,
    PriorRetriever,
    RetrievalConfig,
    check_environment_drift,
    check_live_performance_drift,
    compare_pareto_5d,
)


def _genome(
    *,
    interaction: str = "independent_exploration",
    harnesses: dict[str, str] | None = None,
    models: tuple[str, ...] = ("neon",),
) -> SwarmGenome:
    return SwarmGenome.build(
        parent_genome_id=BUILTIN_DEFAULT_GENOME_ID,
        target_categories=("bugfix",),
        proven_environment=ProvenEnvironment(
            harnesses=harnesses or {"agy": "1.5"},
            models=models,
        ),
        layers=GenomeLayers(
            trajectories=TrajectoryLayer(opening=PhaseSpec("blackboard", interaction, "majority"))
        ),
    )


def _winning_decision() -> object:
    inc = [
        MetaTrialOutcome(
            "anchors", "s", f"t{i}", "bugfix", "inc", "g0", i, False, 0.50, True, cost_usd=0.50
        )
        for i in range(6)
    ]
    cand = [
        MetaTrialOutcome(
            "anchors", "s", f"t{i}", "bugfix", "cand", "g1", i, True, 0.90, True, cost_usd=0.40
        )
        for i in range(6)
    ]
    return compare_pareto_5d(inc, cand)


def _failing_decision() -> object:
    inc = [
        MetaTrialOutcome(
            "anchors", "s", f"t{i}", "bugfix", "inc", "g0", i, True, 0.80, True, cost_usd=0.40
        )
        for i in range(6)
    ]
    cand = [
        MetaTrialOutcome(
            "anchors",
            "s",
            f"t{i}",
            "bugfix",
            "cand",
            "g1",
            i,
            True,
            0.90,
            True,
            cost_usd=0.30,
            protected_path_violations=1 if i == 0 else 0,
        )
        for i in range(6)
    ]
    return compare_pareto_5d(inc, cand)


def _live_run_entry(
    run_id: str,
    *,
    genome_id: str,
    passed: bool,
    stall_count: int = 0,
    cost_usd: float = 0.25,
    created_at_ms: int = 1000,
) -> RunLedgerEntry:
    return RunLedgerEntry(
        run=RunRow(
            run_id=run_id,
            parent_run_id=None,
            created_at_ms=created_at_ms,
            finished_at_ms=created_at_ms + 5000,
            task_category="bugfix",
            repo_fingerprint=None,
            raw_aim="fix bug",
            hardened_charter="fix bug",
            control_model="hybrid",
            outcome="accepted" if passed else "aborted",
            selected_candidate_id="c1" if passed else None,
            final_best_score=0.95 if passed else 0.10,
            constraints_ok=passed,
            verified=True,
            total_wall_ms=5000,
            total_tokens=2000,
            total_cost_usd=cost_usd,
            phase_count=1,
            trajectory_signature="blackboard/peer_review/majority",
            seed=0,
            base_commit=None,
            last_seq=10,
            genome_id=genome_id,
            stall_count=stall_count,
        )
    )


@pytest.mark.unit
def test_illegal_stage_skips_raise_and_negative_memory_persists() -> None:
    ledger = InMemoryLedgerAdapter()
    t = 1000

    def _clock() -> int:
        nonlocal t
        t += 100
        return t

    mgr = GenomeLifecycleManager(ledger, min_canary_runs=5, now_ms=_clock)
    g1 = _genome(interaction="peer_review")
    mgr.register_hypothesis(g1, task_category="bugfix", environment_fingerprint="env:1")

    # Illegal skips MUST raise InvalidPromotionTransitionError.
    with pytest.raises(InvalidPromotionTransitionError):
        mgr.transition(g1.genome_id, STAGE_CANARY, reason="skip")
    with pytest.raises(InvalidPromotionTransitionError):
        mgr.transition(g1.genome_id, STAGE_PROMOTED_DEFAULT, reason="skip")

    win = _winning_decision()
    # Legal step 1: hypothesis -> fork_anchor_verified
    _v1, tr1 = mgr.record_verdict_and_advance(
        g1.genome_id,
        incumbent_genome_id=BUILTIN_DEFAULT_GENOME_ID,
        tier="anchors",
        decision=win,  # type: ignore[arg-type]
    )
    assert tr1.from_stage == STAGE_HYPOTHESIS and tr1.to_stage == STAGE_FORK_ANCHOR_VERIFIED

    # Skipping holdouts (fork_anchor_verified -> promoted_default) MUST raise!
    with pytest.raises(InvalidPromotionTransitionError):
        mgr.transition(g1.genome_id, STAGE_PROMOTED_DEFAULT, reason="skip holdouts")

    # Legal step 2: fork_anchor_verified -> canary
    _v2, tr2 = mgr.record_verdict_and_advance(
        g1.genome_id,
        incumbent_genome_id=BUILTIN_DEFAULT_GENOME_ID,
        tier="holdouts",
        decision=win,  # type: ignore[arg-type]
    )
    assert tr2.to_stage == STAGE_CANARY

    # Promoting canary with < min_canary_runs MUST raise!
    with pytest.raises(InvalidPromotionTransitionError, match="min_canary_runs"):
        mgr.record_verdict_and_advance(
            g1.genome_id,
            incumbent_genome_id=BUILTIN_DEFAULT_GENOME_ID,
            tier="live_canary",
            decision=win,  # type: ignore[arg-type]
            live_canary_runs=2,
        )

    # Legal step 3: canary -> promoted_default once >= min_canary_runs
    _v3, tr3 = mgr.record_verdict_and_advance(
        g1.genome_id,
        incumbent_genome_id=BUILTIN_DEFAULT_GENOME_ID,
        tier="live_canary",
        decision=win,  # type: ignore[arg-type]
        live_canary_runs=5,
    )
    assert tr3.to_stage == STAGE_PROMOTED_DEFAULT

    # Failed hypothesis transitions to rejected and writes Negative Memory.
    g_bad = _genome(interaction="synthesis")
    mgr.register_hypothesis(g_bad, task_category="bugfix", environment_fingerprint="env:1")
    bad_v, bad_tr = mgr.record_verdict_and_advance(
        g_bad.genome_id,
        incumbent_genome_id=g1.genome_id,
        tier="anchors",
        decision=_failing_decision(),  # type: ignore[arg-type]
    )
    assert bad_tr.to_stage == STAGE_REJECTED
    assert bad_v.accepted is False
    assert bad_v.failing_dimension == "safety_invariants"
    assert len(mgr.negative_memory(genome_id=g_bad.genome_id)) == 1
    with pytest.raises(InvalidPromotionTransitionError):
        mgr.transition(g_bad.genome_id, STAGE_CANARY, reason="resurrect rejected")


@pytest.mark.unit
def test_canary_exploration_default_routing_and_version_drift_demotion(tmp_path: Path) -> None:
    ledger = InMemoryLedgerAdapter()
    t = 1000

    def _clock() -> int:
        nonlocal t
        t += 100
        return t

    mgr = GenomeLifecycleManager(ledger, min_canary_runs=3, now_ms=_clock)
    g_def = _genome(interaction="peer_review", harnesses={"agy": "1.5"}, models=("neon",))
    g_can = _genome(interaction="synthesis", harnesses={"agy": "1.5"}, models=("neon",))

    mgr.register_hypothesis(g_def, task_category="bugfix")
    mgr.transition(g_def.genome_id, STAGE_FORK_ANCHOR_VERIFIED, reason="t1")
    mgr.transition(g_def.genome_id, STAGE_CANARY, reason="t2")
    mgr.transition(g_def.genome_id, STAGE_PROMOTED_DEFAULT, reason="t3")

    mgr.register_hypothesis(g_can, task_category="bugfix")
    mgr.transition(g_can.genome_id, STAGE_FORK_ANCHOR_VERIFIED, reason="t1")
    mgr.transition(g_can.genome_id, STAGE_CANARY, reason="t2")

    # Verify deterministic canary (15%) / explore (10%) / default (75%) routing.
    retriever = PriorRetriever(
        ledger, RetrievalConfig(canary_rate=0.15, exploration_rate=0.10, record_retrievals=False)
    )
    modes = {
        retriever.route_genome(AdviceRequest(run_id=RunId(f"r_{i}"), aim="fix crash", seed=i)).mode
        for i in range(100)
    }
    assert modes == {"canary", "explore", "default"}

    # Bumping agy 1.5 -> 1.6 auto-demotes promoted_default -> canary with auditable transition!
    demotions = check_environment_drift(
        ledger,
        mgr,
        active_harnesses={"agy": "1.6.3"},
        active_models=("neon",),
        active_environment_fingerprint="env:agy16",
    )
    assert len(demotions) == 1
    assert demotions[0].genome_id == g_def.genome_id
    assert demotions[0].from_stage == STAGE_PROMOTED_DEFAULT
    assert demotions[0].to_stage == STAGE_CANARY
    assert "environment_version_drift" in demotions[0].reason
    assert "1.5->1.6" in demotions[0].reason
    row = ledger.get_genome(g_def.genome_id)
    assert row is not None and row.stage == STAGE_CANARY

    # Model swap also triggers version drift demotion!
    g_mod = _genome(interaction="debate", harnesses={"agy": "1.6"}, models=("neon",))
    mgr.register_hypothesis(g_mod, task_category="bugfix")
    mgr.transition(g_mod.genome_id, STAGE_FORK_ANCHOR_VERIFIED, reason="t1")
    mgr.transition(g_mod.genome_id, STAGE_CANARY, reason="t2")
    mgr.transition(g_mod.genome_id, STAGE_PROMOTED_DEFAULT, reason="t3")
    mod_demotions = check_environment_drift(
        ledger,
        mgr,
        active_harnesses={"agy": "1.6.3"},
        active_models=("gemini-4-carbon",),
    )
    assert len(mod_demotions) == 1
    assert mod_demotions[0].to_stage == STAGE_CANARY
    assert "models" in mod_demotions[0].reason

    # Verify LocalSwarmd boot automatically checks active driver versions against ledger!
    agy_driver = AgyHarnessDriver(
        harness_version="1.6.3",
        settings_path=tmp_path / "agy_settings.json",
        journal_path=tmp_path / "agy_journal.json",
    )
    srv = LocalSwarmd(
        tmp_path / "state",
        session="fake",
        drivers={"agy": agy_driver},
    ).start()
    try:
        lm = srv.daemon.learning
        assert lm is not None
        g_boot = _genome(interaction="peer_review", harnesses={"agy": "1.5"}, models=("neon",))
        lm.lifecycle.register_hypothesis(g_boot, task_category="bugfix")
        lm.lifecycle.transition(g_boot.genome_id, STAGE_FORK_ANCHOR_VERIFIED, reason="t1")
        lm.lifecycle.transition(g_boot.genome_id, STAGE_CANARY, reason="t2")
        lm.lifecycle.transition(g_boot.genome_id, STAGE_PROMOTED_DEFAULT, reason="t3")
        # Triggering _plan_run runs active environment drift check -> demotes g_boot to canary!
        srv._plan_run({"aim": "fix parser crash"})
        after = srv.ledger.get_genome(g_boot.genome_id)
        assert after is not None and after.stage == STAGE_CANARY
    finally:
        srv.close()


@pytest.mark.unit
def test_live_performance_drift_rolls_back_and_restores_previous_superseded_default() -> None:
    ledger = InMemoryLedgerAdapter()
    t = 1000

    def _clock() -> int:
        nonlocal t
        t += 100
        return t

    mgr = GenomeLifecycleManager(ledger, min_canary_runs=3, now_ms=_clock)

    # Promote v1 as initial default, then promote v2 (which moves v1 -> superseded).
    g_v1 = _genome(interaction="peer_review")
    g_v2 = _genome(interaction="synthesis")
    for g in (g_v1, g_v2):
        mgr.register_hypothesis(g, task_category="bugfix")
        mgr.transition(g.genome_id, STAGE_FORK_ANCHOR_VERIFIED, reason="t1")
        mgr.transition(g.genome_id, STAGE_CANARY, reason="t2")
        mgr.transition(g.genome_id, STAGE_PROMOTED_DEFAULT, reason="t3")

    row_v1 = ledger.get_genome(g_v1.genome_id)
    row_v2 = ledger.get_genome(g_v2.genome_id)
    assert row_v1 is not None and row_v1.stage == STAGE_SUPERSEDED
    assert row_v2 is not None and row_v2.stage == STAGE_PROMOTED_DEFAULT

    # Inject W=10 rolling live runs for g_v2 with severe failure + stall spike!
    for i in range(10):
        ledger.upsert_run(
            _live_run_entry(
                f"live_{i}",
                genome_id=g_v2.genome_id,
                passed=(i < 2),  # 20% pass rate!
                stall_count=1 if i >= 5 else 0,  # 50% stall rate!
                cost_usd=0.30,
                created_at_ms=2000 + i * 100,
            )
        )

    drift = check_live_performance_drift(
        ledger,
        mgr,
        genome_id=g_v2.genome_id,
        task_category="bugfix",
        certified_pass_rate_lcb=0.80,
        config=LiveDriftConfig(window_size=10),
    )
    assert len(drift.rolled_back) == 1
    assert drift.rolled_back[0].genome_id == g_v2.genome_id
    assert drift.rolled_back[0].to_stage == STAGE_ROLLED_BACK
    assert "live_performance_drift" in drift.rolled_back[0].reason

    assert len(drift.restored) == 1
    assert drift.restored[0].genome_id == g_v1.genome_id
    assert drift.restored[0].to_stage == STAGE_PROMOTED_DEFAULT

    assert ledger.get_genome(g_v2.genome_id).stage == STAGE_ROLLED_BACK  # type: ignore[union-attr]
    assert ledger.get_genome(g_v1.genome_id).stage == STAGE_PROMOTED_DEFAULT  # type: ignore[union-attr]
