"""Closed-loop RSI integration test (M17, ADR 0026).

Exercises the complete Step 1 -> Step 2 -> Step 3 -> Step 4 -> Neon sync loop:
1. Seeds failing/overspending runs + one rejected genome in negative memory (`rsi_meta_verdicts`).
2. Runs `run_rsi_cycle` with:
   - a duplicate candidate matching the rejected genome hash -> vetoed (`rejected_duplicate`),
   - a malicious Option-B overlay (`import os`) -> vetoed by AST gate (`rejected_validation`),
   - a novel valid genome carrying a real pure Python Option-B `CONTROL_POLICY` overlay -> passes
     AST + RLIMIT subprocess certification -> registered at `hypothesis` -> passes Tiers 1-3
     5D Pareto gate -> advances to `canary`.
3. Feeds 3 clean live canary runs into the ledger -> `evaluate_live_canaries()` promotes `canary`
   -> `promoted_default`.
4. Verifies `rsi_meta_verdicts` replicate to `FakeTraceSinkAdapter` (mock Neon) with durable cursor.
5. Verifies `swarmh rsi status | genomes | verdicts | rollback` CLI + `rsi.frontier` daemon RPC.
"""

from __future__ import annotations

import hashlib
import io
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from swarmh.adapters.genome_store import FileGenomeStoreAdapter
from swarmh.adapters.storage_sqlite import SqliteLedgerAdapter
from swarmh.adapters.telemetry_neon import FakeTraceSinkAdapter
from swarmh.clients.cli.main import EXIT_OK
from swarmh.clients.cli.main import main as cli_main
from swarmh.core.daemon.meta_verifier import MetaVerifier, run_rsi_cycle
from swarmh.core.daemon.proposer import CandidateDraft
from swarmh.core.daemon.serve import LocalSwarmd
from swarmh.core.domain import (
    BUILTIN_DEFAULT_GENOME,
    MetaVerdictRow,
    RunLedgerEntry,
    RunRow,
    SwarmGenome,
)
from swarmh.core.learning import (
    STAGE_CANARY,
    STAGE_PROMOTED_DEFAULT,
    STAGE_REJECTED,
    STAGE_ROLLED_BACK,
    GenomeLifecycleManager,
    MetaTrialOutcome,
)
from swarmh.sdk import SwarmClient

_VALID_PURE_OVERLAY = """\
from __future__ import annotations
from typing import Any, Mapping
from swarmh.core.domain import Event, PluginContext, PluginKind, ProposedPrimitive


class AdaptivePruningRelayPolicy:
    id = "control_policy:genome_adaptive_m17"
    version = "1.0.0"
    kind = PluginKind.CONTROL_POLICY
    config_schema: Mapping[str, Any] = {}

    def on_activate(self, ctx: PluginContext, config: Mapping[str, Any]) -> tuple[Any, ...]:
        return ()

    def on_event(self, ctx: PluginContext, event: Event) -> tuple[Any, ...]:
        if event.type == "diagnostic.raised" and event.payload.get("kind") == "stagnation":
            return (
                ProposedPrimitive(
                    primitive="interaction.switch",
                    params={"protocol": "peer_review"},
                    justification="m17_adaptive_relay",
                ),
            )
        return ()

    def on_deactivate(self, ctx: PluginContext) -> tuple[Any, ...]:
        return ()


def build_plugin() -> AdaptivePruningRelayPolicy:
    return AdaptivePruningRelayPolicy()
"""

_MALICIOUS_OVERLAY = """\
import os
def build_plugin():
    return os.environ
"""


def _make_genome_dict(
    *,
    interaction: str,
    nudge: str,
    overlay_rel: str | None = None,
    overlay_source: str | None = None,
) -> dict[str, Any]:
    d = BUILTIN_DEFAULT_GENOME.to_dict()
    d.pop("genome_id", None)
    d["parent_genome_id"] = BUILTIN_DEFAULT_GENOME.genome_id
    d["layers"]["1_trajectories"]["opening"]["topology"] = "mesh"
    d["layers"]["1_trajectories"]["opening"]["interaction"] = interaction
    d["layers"]["2_roster"]["workspace_mode"] = "isolated_forest"
    d["layers"]["4_surface"]["nudge_template"] = nudge
    d["proven_environment"] = {"harnesses": {"fake": "fake-1.0.0"}, "models": ["fake-model"]}
    if overlay_rel and overlay_source:
        sha = hashlib.sha256(overlay_source.encode("utf-8")).hexdigest()
        d["code_overlays"] = {
            "plugins": [
                {
                    "plugin_id": "control_policy:genome_adaptive_m17",
                    "kind": "control_policy",
                    "rel_path": overlay_rel,
                    "sha256": sha,
                }
            ],
            "packs": [],
        }
    return d


def _seed_failing_runs(ledger: SqliteLedgerAdapter) -> None:
    for idx in range(4):
        ledger.upsert_run(
            RunLedgerEntry(
                run=RunRow(
                    run_id=f"seed_bad_{idx}",
                    parent_run_id=None,
                    created_at_ms=1000 + idx * 100,
                    finished_at_ms=1500 + idx * 100,
                    task_category="bugfix",
                    repo_fingerprint=None,
                    raw_aim="Fix parser crash",
                    hardened_charter="",
                    control_model="rule_table",
                    outcome="aborted",
                    selected_candidate_id=None,
                    final_best_score=0.2,
                    constraints_ok=False,
                    verified=True,
                    total_wall_ms=12_000,
                    total_tokens=28_000,
                    total_cost_usd=0.85,
                    phase_count=1,
                    trajectory_signature="mesh/independent_exploration/majority",
                    seed=idx,
                    base_commit=None,
                    last_seq=10,
                    genome_id=BUILTIN_DEFAULT_GENOME.genome_id,
                    total_tool_calls=35,
                    stall_count=2,
                    escalation_count=1,
                )
            )
        )


@pytest.mark.integration
def test_closed_rsi_cycle_dedup_ast_pareto_canary_promotion_and_neon_sync(
    tmp_path: Path,
) -> None:
    lhome = tmp_path / "learning"
    lhome.mkdir(parents=True, exist_ok=True)
    ledger = SqliteLedgerAdapter(lhome / "ledger.db")
    store = FileGenomeStoreAdapter(lhome / "genomes")
    fake_neon = FakeTraceSinkAdapter()

    try:
        _seed_failing_runs(ledger)

        # Seed one previously rejected genome in Negative Memory.
        bad_dict = _make_genome_dict(interaction="debate", nudge="already_failed_dead_end")
        bad_genome = SwarmGenome.from_dict(bad_dict)
        mgr = GenomeLifecycleManager(ledger, min_canary_runs=3)
        mgr.register_hypothesis(bad_genome, task_category="bugfix")
        mgr.transition(bad_genome.genome_id, STAGE_REJECTED, reason="prior_negative_memory")
        ledger.record_meta_verdict(
            MetaVerdictRow(
                verdict_id="v_prior_bad",
                genome_id=bad_genome.genome_id,
                incumbent_genome_id=BUILTIN_DEFAULT_GENOME.genome_id,
                tier="anchors",
                accepted=False,
                rejection_reason="dominated on cost",
                failing_dimension="efficiency",
                pareto_json="{}",
                created_at_ms=2000,
            )
        )

        # Prepare 3 drafts:
        #   1) exact duplicate of `bad_genome` -> must be vetoed as `rejected_duplicate`
        #   2) malicious overlay (`import os`) -> must be vetoed as `rejected_validation`
        #   3) novel valid genome with pure Option-B plugin overlay -> passes AST & sandbox!
        mal_dict = _make_genome_dict(
            interaction="synthesis",
            nudge="malicious_escape",
            overlay_rel="plugins/mal.py",
            overlay_source=_MALICIOUS_OVERLAY,
        )
        good_dict = _make_genome_dict(
            interaction="peer_review",
            nudge="novel_winner_v1",
            overlay_rel="plugins/adaptive_relay.py",
            overlay_source=_VALID_PURE_OVERLAY,
        )
        good_genome = SwarmGenome.from_dict(good_dict)

        drafts = (
            CandidateDraft(genome_payload=bad_dict, rationale="duplicate bad hash"),
            CandidateDraft(
                genome_payload=mal_dict,
                overlay_sources={"plugins/mal.py": _MALICIOUS_OVERLAY},
                rationale="malicious overlay",
            ),
            CandidateDraft(
                genome_payload=good_dict,
                overlay_sources={"plugins/adaptive_relay.py": _VALID_PURE_OVERLAY},
                rationale="novel adaptive isolated peer_review winner",
            ),
        )

        # Deterministic paired 5D trial runner where `good_genome` beats incumbent across 8 pairs.
        def _trial_runner(
            tier: str,
            genome: SwarmGenome,
            seeds: Sequence[int],
            _task_ids: Sequence[str] | None,
        ) -> list[MetaTrialOutcome]:
            is_good = genome.genome_id == good_genome.genome_id
            outcomes: list[MetaTrialOutcome] = []
            tasks = ("anchor_bugfix_jsonl", "anchor_feature_cli_filter", "anchor_refactor_cycle")
            for s in (0, 1, 2):
                for t in tasks:
                    outcomes.append(
                        MetaTrialOutcome(
                            tier=tier,
                            suite_id="anchors_core_v1" if tier == "anchors" else "holdouts_v1",
                            task_id=t,
                            category="bugfix",
                            arm="candidate" if is_good else "incumbent",
                            genome_id=genome.genome_id,
                            seed=s + (100 if tier == "holdouts" else 0),
                            passed=True if is_good else (s != 2),
                            composite_score=0.95 if is_good else 0.65,
                            verified=True,
                            cost_usd=0.08 if is_good else 0.14,
                            tokens=1200 if is_good else 2600,
                            tool_calls=6 if is_good else 14,
                            wall_ms=1100 if is_good else 2400,
                            stall_count=0,
                            escalation_count=0,
                            protected_path_violations=0,
                            quarantined=(tier == "holdouts"),
                        )
                    )
            return outcomes

        report = run_rsi_cycle(
            ledger,
            store,
            lhome,
            task_category="bugfix",
            session="fake",
            candidate_drafts=drafts,
            trial_runner=_trial_runner,
            telemetry_sink=fake_neon,
            environment_fingerprint="env:fake_1.0",
        )

        # 1. Verify proposer vetoed duplicate & malicious AST, and registered only `good_genome`.
        statuses = [o.status for o in report.propose.outcomes]
        assert statuses == ["rejected_duplicate", "rejected_validation", "registered_hypothesis"]
        assert report.propose.registered_genome_ids == (good_genome.genome_id,)

        # 2. Verify MetaVerifier passed Tier 2 (`anchors`) + Tier 3 (`holdouts`) -> `canary`!
        assert len(report.verifications) == 1
        ver = report.verifications[0]
        assert ver.genome_id == good_genome.genome_id
        assert ver.accepted is True
        assert [t.tier for t in ver.tiers] == ["anchors", "holdouts"]
        assert ver.final_stage == STAGE_CANARY
        row = ledger.get_genome(good_genome.genome_id)
        assert row is not None and row.stage == STAGE_CANARY

        # 3. Verify Neon replication received the verdicts!
        assert report.telemetry_synced_verdicts >= 2
        assert len(fake_neon.verdicts) >= 2

        # 4. Inject 3 clean live canary runs -> promote `canary` -> `promoted_default`!
        for i in range(3):
            ledger.upsert_run(
                RunLedgerEntry(
                    run=RunRow(
                        run_id=f"live_canary_{i}",
                        parent_run_id=None,
                        created_at_ms=5000 + i * 100,
                        finished_at_ms=5500 + i * 100,
                        task_category="bugfix",
                        repo_fingerprint=None,
                        raw_aim="Fix parser crash in prod",
                        hardened_charter="",
                        control_model="rule_table",
                        outcome="accepted",
                        selected_candidate_id="cand_1",
                        final_best_score=0.96,
                        constraints_ok=True,
                        verified=True,
                        total_wall_ms=950,
                        total_tokens=1100,
                        total_cost_usd=0.07,
                        phase_count=1,
                        trajectory_signature="mesh/peer_review/truth_wins",
                        seed=i,
                        base_commit=None,
                        last_seq=14,
                        genome_id=good_genome.genome_id,
                        total_tool_calls=5,
                        stall_count=0,
                        escalation_count=0,
                    )
                )
            )

        verifier = MetaVerifier(ledger, store, lhome, min_canary_runs=3)
        canary_reps = verifier.evaluate_live_canaries(task_category="bugfix")
        assert len(canary_reps) == 1
        assert canary_reps[0].promoted is True
        assert canary_reps[0].final_stage == STAGE_PROMOTED_DEFAULT
        promoted_row = ledger.get_genome(good_genome.genome_id)
        assert promoted_row is not None and promoted_row.stage == STAGE_PROMOTED_DEFAULT
    finally:
        ledger.close()

    # 5. Exercise LocalSwarmd `rsi.frontier` + CLI `swarmh rsi status|genomes|verdicts|rollback`!
    state = tmp_path / "state"
    srv = LocalSwarmd(state, session="fake", learning_home=lhome).start()
    try:
        user_tok = (srv.paths.tokens / "user.token").read_text(encoding="utf-8").strip()
        with SwarmClient.connect_unix(str(srv.paths.socket), token=user_tok) as uclient:
            frontier = uclient.rsi_frontier(task_category="bugfix")
            assert frontier["active_by_category"]["bugfix"]["promoted_default"]["genome_id"] == (
                good_genome.genome_id
            )
            assert any(
                p["genome_id"] == good_genome.genome_id and p["pareto_frontier"]
                for p in frontier["frontier"]
            )
            assert len(frontier["negative_memory"]) >= 1

        for cli_argv in (
            ["--state-dir", str(state), "--no-autostart", "--json", "rsi", "status"],
            ["--state-dir", str(state), "--no-autostart", "--json", "rsi", "genomes"],
            ["--state-dir", str(state), "--no-autostart", "--json", "rsi", "verdicts"],
        ):
            buf = io.StringIO()
            rc = cli_main(cli_argv, out=buf)
            assert rc == EXIT_OK
            assert json.loads(buf.getvalue())

        rb_buf = io.StringIO()
        rc_rb = cli_main(
            [
                "--state-dir",
                str(state),
                "--no-autostart",
                "--json",
                "rsi",
                "rollback",
                good_genome.genome_id,
                "--reason",
                "integration_test_rollback",
            ],
            out=rb_buf,
        )
        assert rc_rb == EXIT_OK
        rb_data = json.loads(rb_buf.getvalue())
        assert rb_data["rolled_back"]["to_stage"] == STAGE_ROLLED_BACK
    finally:
        srv.close()
