"""`swarmh bench` runner: drive a suite's trials through the real bus on fakes (M10-T4, ADR 0020).

Each trial is a full run, primitive by primitive, through one `SwarmDaemon` (bus, planes,
plugins, evaluation gateway, lifecycle, ledger):

    run.create -> intake (+ recorded RSI advice for RSI arms) -> objective.propose ->
    config.propose (the arm's policy, or the adopted advice) -> per agent: usage + candidate ->
    peer approvals -> evaluation.request -> decision.request -> run.terminate

The agents are scripted (fake harness), and candidate quality is the suite's deterministic
ground truth (`simulate_candidates`). What varies between arms is exactly what a policy
controls: the roster, and how the decision protocol turns candidates, peer approvals and
independent evaluations into a selection. Every finished run is ingested into the bench's own
ledger and re-distilled before the next trial, so RSI arms learn only from earlier trials.

Usage: `python -m swarmh.core.daemon.bench SUITE.json --out DIR` (or `swarmh bench`).
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from swarmh.adapters.evaluator_deterministic import DeterministicVerifierAdapter, SubprocessRunner
from swarmh.adapters.evaluator_fake import FakeEvaluatorAdapter
from swarmh.adapters.export_tabular import (
    CsvTableWriter,
    OutputDirNotEmptyError,
    prepare_output_dir,
    write_json_document,
)
from swarmh.adapters.harness_agy import AgyHarnessDriver
from swarmh.adapters.harness_claude import ClaudeHarnessDriver
from swarmh.adapters.harness_codex import CodexHarnessDriver
from swarmh.adapters.harness_fake import FakeHarnessDriver
from swarmh.adapters.harness_opencode import OpenCodeHarnessDriver
from swarmh.adapters.harness_pi import PiHarnessDriver
from swarmh.adapters.session_fake import FakeSessionAdapter
from swarmh.adapters.session_hc import HcSessionAdapter
from swarmh.adapters.storage_memory import InMemoryLedgerAdapter, InMemoryStorageAdapter
from swarmh.adapters.storage_sqlite import (
    SqliteLedgerAdapter,
    SqliteStorageAdapter,
    seed_archived_run_events,
)
from swarmh.adapters.workspace_git import (
    GitWorkspaceAdapter,
    copy_overlay_tree,
    list_archived_bundles,
    load_archived_events,
    materialize_anchor_repo,
)
from swarmh.core.daemon.learning import LearningConfig
from swarmh.core.daemon.runtime import SwarmDaemon
from swarmh.core.domain import (
    BUILTIN_DEFAULT_GENOME,
    Actor,
    ActorKind,
    CommandReply,
    CommandStatus,
    Envelope,
    HarnessDriverPort,
    IntakeAdvice,
    LedgerPort,
    PrimitiveMode,
    PromotionRow,
    RunId,
    SessionPort,
    StoragePort,
    SwarmGenome,
)
from swarmh.core.kernel import ManualClock, internal_command_ids
from swarmh.core.learning import (
    ANCHORS_CORE_V1_SUITE_ID,
    BENCH_RECORD_COLUMNS,
    BENCH_SCHEMA_VERSION,
    AnchorTaskSpec,
    BenchComparison,
    BenchPolicy,
    BenchRecord,
    BenchSuite,
    BenchTrial,
    DistillerConfig,
    ForkTaskSpec,
    MetaBenchPortfolio,
    MetaBenchSuite,
    MetaTrialOutcome,
    RetrievalConfig,
    classify_task,
    compare,
    load_anchors_core_v1,
    load_suite_dir,
    make_record,
    plan_trials,
    promotions_for,
    simulate_candidates,
)
from swarmh.presets import available_bench_suites, load_bench_suite

BENCH_USER = Actor(kind=ActorKind.USER, id="bench")
INTAKE_AGENT = Actor(kind=ActorKind.SWARM_AGENT, id="intake-1")
USAGE_METER = Actor(kind=ActorKind.SERVICE, id="usage_meter")
BENCH_EVALUATOR_ID = "eval:bench"


class BenchError(RuntimeError):
    """A trial could not be driven (a primitive the script depends on was rejected)."""


@dataclass(frozen=True, slots=True)
class BenchResult:
    bench_id: str
    suite: BenchSuite
    records: tuple[BenchRecord, ...]
    comparison: BenchComparison
    promotions: tuple[PromotionRow, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "bench_schema_version": BENCH_SCHEMA_VERSION,
            "bench_id": self.bench_id,
            "suite": self.suite.to_dict(),
            "records": [r.to_row() for r in self.records],
            "comparison": self.comparison.to_dict(),
            "promotions": [p.to_row() for p in self.promotions],
        }


class BenchRunner:
    """Runs one suite. `out_dir=None` keeps everything in memory (tests)."""

    def __init__(
        self,
        suite: BenchSuite,
        *,
        out_dir: str | Path | None = None,
        distiller: DistillerConfig | None = None,
        promote_into: LedgerPort | None = None,
    ) -> None:
        self._suite = suite
        self._out = Path(out_dir) if out_dir is not None else None
        self._promote_into = promote_into
        if self._out is not None:
            try:
                prepare_output_dir(self._out)
            except OutputDirNotEmptyError as exc:
                msg = f"bench {exc} (benches start cold)"
                raise BenchError(msg) from exc
            self._storage: StoragePort = SqliteStorageAdapter(self._out / "store")
            self._ledger: LedgerPort = SqliteLedgerAdapter(self._out / "ledger.db")
        else:
            self._storage = InMemoryStorageAdapter()
            self._ledger = InMemoryLedgerAdapter()
        self._evaluator = FakeEvaluatorAdapter(evaluator_id=BENCH_EVALUATOR_ID)
        self._clock = ManualClock()
        harnesses = sorted({str(a["harness"]) for p in suite.policies.values() for a in p.agents})
        self._daemon = SwarmDaemon(
            storage=self._storage,
            session_port=FakeSessionAdapter(),
            drivers={h: FakeHarnessDriver(h) for h in harnesses},
            evaluators={BENCH_EVALUATOR_ID: self._evaluator},
            default_evaluator_id=BENCH_EVALUATOR_ID,
            clock=self._clock,
            monitor_staleness=False,
            ledger=self._ledger,
            learning_config=LearningConfig(
                distiller=distiller if distiller is not None else DistillerConfig(),
                retrieval=RetrievalConfig(exploration_rate=suite.exploration_rate),
            ),
        )
        self._n = 0

    @property
    def ledger(self) -> LedgerPort:
        return self._ledger

    def close(self) -> None:
        self._daemon.close()
        self._ledger.close()
        close = getattr(self._storage, "close", None)
        if callable(close):
            close()

    # -- driving ---------------------------------------------------------------------------

    def _send(
        self,
        run_id: RunId,
        actor: Actor,
        primitive: str,
        params: Mapping[str, Any],
        *,
        mode: PrimitiveMode = PrimitiveMode.COMMAND,
        required: bool = True,
    ) -> CommandReply:
        self._n += 1
        envelope_id, command_id = internal_command_ids(self._daemon.bus, run_id, "bench", self._n)
        reply = self._daemon.bus.dispatch(
            Envelope(
                envelope_id=envelope_id,
                command_id=command_id,
                run_id=run_id,
                actor=actor,
                mode=mode,
                primitive=primitive,
                params=dict(params),
            )
        )
        if required and reply.status is not CommandStatus.ACCEPTED:
            msg = (
                f"{run_id}: {primitive} was {reply.status.value}: {reply.error_code} {reply.reason}"
            )
            raise BenchError(msg)
        return reply

    def _choose_policy(
        self, trial: BenchTrial, advice: IntakeAdvice | None
    ) -> tuple[BenchPolicy, list[dict[str, str]], bool]:
        """The arm's policy, or for an RSI arm the advice's suggestion (with its adoptions)."""
        base = self._suite.policies[trial.arm.policy]
        if not trial.arm.rsi or advice is None or advice.suggested_transition is None:
            return base, [], bool(advice.explore) if advice is not None else False
        chosen = self._suite.policy_by_signature(advice.suggested_transition)
        if chosen is None:
            # The suggestion is not a policy this suite can field: the trial runs the arm's own
            # policy, so it neither explored nor adopted anything (M10-check N3).
            return base, [], False
        adoptions: list[dict[str, str]] = []
        if advice.suggested_ref is not None and not advice.explore:
            item = advice.item("prior", advice.suggested_ref)
            if item is not None:
                adoptions.append({"kind": "prior", "ref_id": item.ref_id, "as": item.mode})
        if not advice.explore:
            for item in advice.items:
                if item.kind == "lesson" and item.transition == chosen.signature:
                    adoptions.append({"kind": "lesson", "ref_id": item.ref_id, "as": item.mode})
        return chosen, adoptions, advice.explore

    def _run_trial(self, trial: BenchTrial) -> BenchRecord:
        run_id = RunId(trial.run_id)
        task = trial.task
        self._send(
            run_id,
            BENCH_USER,
            "run.create",
            {
                "aim": task.aim,
                "approval_mode": "autonomous",
                "metadata": {
                    "task_category": task.task_category,
                    "seed": trial.seed,
                    "base_commit": task.base_commit,
                    "bench_id": trial.bench_id,
                    "bench_arm": trial.arm.name,
                    "rsi": trial.arm.rsi,
                    "rsi_options": list(self._suite.signatures),
                },
            },
        )
        self._daemon.objective_manager.start_intake(run_id, actor=BENCH_USER, spawn_agents=False)
        raw_advice = self._daemon.bus.state_store.projections(run_id).control.rsi_advice
        advice = IntakeAdvice.from_dict(raw_advice) if raw_advice is not None else None
        policy, adoptions, explored = self._choose_policy(trial, advice)

        self._send(
            run_id,
            INTAKE_AGENT,
            "objective.propose",
            {"statement": task.aim, "success_criteria": ["independent evaluator passes"]},
            mode=PrimitiveMode.PROPOSAL,
        )
        config: dict[str, Any] = {
            "topology": policy.topology,
            "interaction": policy.interaction,
            "decision": policy.decision,
            "agents": [dict(a) for a in policy.agents],
            "evaluators": [{"evaluator_id": BENCH_EVALUATOR_ID, "kind": "fake"}],
        }
        if policy.decision_config:
            config["decision_config"] = dict(policy.decision_config)
        if policy.interaction_config:
            config["interaction_config"] = dict(policy.interaction_config)
        if adoptions:
            config["rsi_adoptions"] = adoptions
        self._send(run_id, INTAKE_AGENT, "config.propose", config, mode=PrimitiveMode.PROPOSAL)

        candidates = simulate_candidates(task, trial.seed, policy.agents)
        for cand in candidates:
            self._evaluator.set_candidate_outcome(
                cand.candidate_id,
                constraints_satisfied=cand.constraints_ok,
                composite=cand.composite,
            )
        for cand in candidates:
            self._clock.advance(1.0)
            self._send(
                run_id,
                USAGE_METER,
                "agent.usage",
                {
                    "agent_id": cand.agent_id,
                    "input_tokens": cand.tokens // 2,
                    "output_tokens": cand.tokens - cand.tokens // 2,
                    "cost_usd": cand.cost_usd,
                },
            )
            self._send(
                run_id,
                Actor(ActorKind.SWARM_AGENT, cand.agent_id),
                "candidate.publish",
                {"candidate_id": cand.candidate_id, "summary": f"{task.task_id} attempt"},
            )
        # Peers vote for the candidate that *looks* best (composite), unaware of constraints:
        # vote-based protocols can be fooled, truth-gated ones cannot.
        for cand in candidates:
            others = [c for c in candidates if c.agent_id != cand.agent_id]
            if not others:
                continue
            pick = max(others, key=lambda c: (c.composite, c.candidate_id))
            self._send(
                run_id,
                Actor(ActorKind.SWARM_AGENT, cand.agent_id),
                "candidate.approve",
                {"candidate_id": pick.candidate_id, "revision": 1},
                required=False,
            )
        self._clock.advance(1.0)
        if self._status(run_id) not in {"terminated", "completed"}:
            self._send(run_id, BENCH_USER, "evaluation.request", {"category": "artifact"})
        if self._status(run_id) not in {"terminated", "completed"}:
            self._send(run_id, BENCH_USER, "decision.request", {"reason": "bench"})
        if self._status(run_id) not in {"terminated", "completed"}:
            proj = self._daemon.bus.state_store.projections(run_id)
            latest = proj.control.latest_decision
            if latest is not None and latest.accepted and latest.selected_candidate_id:
                params: dict[str, Any] = {
                    "outcome": "accepted",
                    "selected_candidate_id": latest.selected_candidate_id,
                }
            else:
                params = {"outcome": "aborted", "reason": "no accepted decision"}
            self._send(run_id, BENCH_USER, "run.terminate", params)

        learning = self._daemon.learning
        if learning is not None and learning.last_error is not None:
            raise BenchError(learning.last_error)
        entry = self._ledger.get_run(str(run_id))
        if entry is None:
            msg = f"{run_id}: finished run missing from the bench ledger"
            raise BenchError(msg)
        return make_record(trial, entry, policy=policy.name, explored=explored)

    def _status(self, run_id: RunId) -> str:
        return self._daemon.bus.state_store.projections(run_id).run_state.status

    def run(self) -> BenchResult:
        records = tuple(self._run_trial(t) for t in plan_trials(self._suite))
        comparison = compare(
            records,
            self._suite.baseline,
            self._suite.treatment,
            min_improvement=self._suite.min_improvement,
        )
        promotions = promotions_for(self._suite.bench_id, comparison, records)
        for promo in promotions:
            self._ledger.record_promotion(promo)
            if self._promote_into is not None:
                self._promote_into.record_promotion(promo)
        result = BenchResult(
            bench_id=self._suite.bench_id,
            suite=self._suite,
            records=records,
            comparison=comparison,
            promotions=promotions,
        )
        if self._out is not None:
            write_json_document(self._out / "bench.json", result.to_dict())
            CsvTableWriter().write(
                str(self._out / "records"), BENCH_RECORD_COLUMNS, [r.to_row() for r in records]
            )
        return result


def run_bench(
    suite: BenchSuite,
    *,
    out_dir: str | Path | None = None,
    distiller: DistillerConfig | None = None,
    promote_into: LedgerPort | None = None,
) -> BenchResult:
    runner = BenchRunner(suite, out_dir=out_dir, distiller=distiller, promote_into=promote_into)
    try:
        return runner.run()
    finally:
        runner.close()


def load_suite(path_or_name: str | Path) -> BenchSuite:
    """A suite JSON file, or the name of a shipped suite (`bench_policy_ab`, ...)."""
    path = Path(path_or_name)
    if not path.exists() and str(path_or_name) in available_bench_suites():
        return BenchSuite.from_dict(load_bench_suite(str(path_or_name)))
    return BenchSuite.from_dict(json.loads(path.read_text(encoding="utf-8")))


def format_summary(result: BenchResult) -> str:
    cmp = result.comparison
    lines = [f"bench {result.bench_id}: {len(result.records)} trials"]
    lines.append(
        f"{'arm':<14}{'trials':>7}{'pass':>7}{'rate':>8}{'score':>9}{'$':>10}{'score/$':>10}"
    )
    for arm in cmp.arms:
        spd = f"{arm.score_per_usd:.2f}" if arm.score_per_usd is not None else "-"
        lines.append(
            f"{arm.arm:<14}{arm.trials:>7}{arm.passes:>7}{arm.pass_rate:>8.2f}"
            f"{arm.mean_score:>9.3f}{arm.total_cost_usd:>10.4f}{spd:>10}"
        )
    lines.append(
        f"{cmp.treatment.arm} vs {cmp.baseline.arm}: paired score delta "
        f"{cmp.paired_score_delta:+.4f} over {cmp.pairs} pairs; improved: "
        f"{cmp.improved_metric or 'no'}"
    )
    if result.promotions:
        lines.append("promoted: " + ", ".join(p.ref_id for p in result.promotions))
    else:
        lines.append("promoted: nothing")
    return "\n".join(lines)


def load_meta_portfolio(learning_home: Path | str) -> MetaBenchPortfolio:
    """Discover all 3 Meta-Verifier tiers (`forks`, `anchors`, quarantined `holdouts`) (M15)."""
    home = Path(learning_home).resolve()

    # Tier 1: archived historical failed/stalled/escalated runs under <learning_home>/bundles/
    forks: list[ForkTaskSpec] = []
    for manifest in list_archived_bundles(home / "bundles"):
        rid = str(manifest.get("run_id") or "").strip()
        bundle_path = str(manifest.get("bundle_path") or "").strip()
        events_path = str(manifest.get("events_path") or "").strip()
        if not rid or not bundle_path:
            continue
        aim = str(manifest.get("aim") or "")
        at_seq = int(manifest.get("bundle_seq") or manifest.get("last_seq") or 1)
        forks.append(
            ForkTaskSpec(
                run_id=rid,
                at_seq=max(1, at_seq),
                category=str(manifest.get("task_category") or classify_task(aim)),
                aim=aim,
                bundle_path=bundle_path,
                events_path=events_path,
                outcome=str(manifest.get("outcome") or ""),
            )
        )

    # Tier 2: shipped anchors_core_v1 + any installed suites under <learning_home>/suites/anchors/
    anchors: list[MetaBenchSuite] = [load_anchors_core_v1()]
    anchors_dir = home / "suites" / "anchors"
    if anchors_dir.is_dir():
        for entry in sorted(anchors_dir.iterdir()):
            if (entry / "suite.json").is_file():
                suite = load_suite_dir(entry, default_tier="anchors", force_quarantined=False)
                if suite.suite_id != ANCHORS_CORE_V1_SUITE_ID:
                    anchors.append(suite)

    # Tier 3: quarantined holdouts under <learning_home>/suites/holdouts/
    holdouts: list[MetaBenchSuite] = []
    holdouts_dir = home / "suites" / "holdouts"
    if holdouts_dir.is_dir():
        for entry in sorted(holdouts_dir.iterdir()):
            if (entry / "suite.json").is_file():
                holdouts.append(
                    load_suite_dir(entry, default_tier="holdouts", force_quarantined=True)
                )

    return MetaBenchPortfolio(
        forks=tuple(forks),
        anchors=tuple(anchors),
        holdouts=tuple(holdouts),
    )


@dataclass(frozen=True, slots=True)
class MetaBenchResult:
    """Result of running a Tier-1/Tier-2/Tier-3 Meta-Verifier suite."""

    suite_id: str
    tier: str
    session: str
    outcomes: tuple[MetaTrialOutcome, ...]

    def to_dict(self, *, redacted: bool = False) -> dict[str, Any]:
        passed = sum(1 for o in self.outcomes if o.passed)
        total = len(self.outcomes)
        return {
            "suite_id": self.suite_id,
            "tier": self.tier,
            "session": self.session,
            "trials": total,
            "passed": passed,
            "pass_rate": round(passed / total, 6) if total else 0.0,
            "outcomes": [o.to_dict(redacted=redacted) for o in self.outcomes],
        }


def _real_drivers_map() -> dict[str, HarnessDriverPort]:
    return {
        "agy": AgyHarnessDriver(),
        "codex": CodexHarnessDriver(),
        "claude": ClaudeHarnessDriver(),
        "opencode": OpenCodeHarnessDriver(),
        "pi": PiHarnessDriver(),
    }


def _extract_verified_score(
    eval_result: Mapping[str, Any], candidate_id: str
) -> tuple[bool, float, int]:
    art = eval_result.get("artifact")
    if not isinstance(art, Mapping):
        return False, 0.0, 0
    constraints = art.get("constraints_satisfied")
    passed = isinstance(constraints, Mapping) and bool(constraints.get(candidate_id, False))
    scores = art.get("scores")
    score = 0.0
    if isinstance(scores, Mapping):
        entry = scores.get(candidate_id)
        if isinstance(entry, Mapping):
            raw = entry.get("composite", 0.0)
            score = float(raw) if isinstance(raw, (int, float)) else 0.0
        elif isinstance(entry, (int, float)):
            score = float(entry)
    violations_map = eval_result.get("protected_path_violations")
    violations = 0
    if isinstance(violations_map, Mapping):
        v = violations_map.get(candidate_id)
        if isinstance(v, (list, tuple)):
            violations = len(v)
    return passed, score, violations


def _run_single_anchor_trial(
    task: AnchorTaskSpec,
    *,
    suite_id: str,
    seed: int,
    session: str,
    arm: str,
    genome: SwarmGenome,
    work_root: Path,
    harness: str,
    model: str,
    effort: str | None,
    max_wall_seconds: float,
    max_cost_usd: float,
    apply_golden_in_fake: bool,
    hc_binary: str = "hc",
) -> MetaTrialOutcome:
    if task.source_dir is None:
        raise BenchError(f"anchor task '{task.task_id}' has no source_dir")
    t0 = time.monotonic()
    trial_dir = work_root / f"{task.task_id}_s{seed}_{arm}"
    repo_dir = trial_dir / "repo"
    ws_root = trial_dir / "workspaces"
    materialize_anchor_repo(Path(task.source_dir) / "repo", repo_dir)

    workspace = GitWorkspaceAdapter(ws_root)
    verifier = DeterministicVerifierAdapter(
        evaluator_id="eval:deterministic",
        runner=SubprocessRunner(),
        snapshot_reader=workspace,
        default_profile=task.verifier_profile,
    )
    drivers: dict[str, HarnessDriverPort]
    session_port: SessionPort
    owns_session = False
    if session == "hc":
        drivers = _real_drivers_map()
        descriptors = {k: d.capability_descriptor() for k, d in drivers.items()}
        session_port = HcSessionAdapter(hc_binary=hc_binary, descriptors=descriptors)
        owns_session = True
    else:
        drivers = {"fake": FakeHarnessDriver("fake")}
        session_port = FakeSessionAdapter()

    storage = InMemoryStorageAdapter()
    daemon = SwarmDaemon(
        storage=storage,
        session_port=session_port,
        drivers=drivers,
        evaluators={"eval:deterministic": verifier},
        default_evaluator_id="eval:deterministic",
        workspace=workspace,
        monitor_staleness=False,
        async_evaluations=False,
        # Prevent in-process anchor trial agents from auto-spawning orphan swarmhd in /tmp.
        spawn_env_provider=lambda _rid, _aid: {"SWARMH_NO_AUTOSTART": "1"},
    )
    run_id = RunId(f"{'holdout_' if task.quarantined else 'anchor_'}{task.task_id}_s{seed}_{arm}")
    seq_n = 0

    def _send(
        primitive: str,
        params: Mapping[str, Any],
        actor: Actor = BENCH_USER,
    ) -> CommandReply:
        nonlocal seq_n
        seq_n += 1
        env_id, cmd_id = internal_command_ids(daemon.bus, run_id, "mb", seq_n)
        return daemon.bus.dispatch(
            Envelope(
                envelope_id=env_id,
                command_id=cmd_id,
                run_id=run_id,
                actor=actor,
                mode=PrimitiveMode.COMMAND,
                primitive=primitive,
                params=dict(params),
            )
        )

    try:
        _send(
            "run.create",
            {
                "aim": task.aim,
                "working_dir": str(repo_dir),
                "approval_mode": "autonomous",
                "budget": {
                    "max_wall_seconds": max(1, int(max_wall_seconds)),
                    "max_cost_usd": float(max_cost_usd),
                },
                "metadata": {
                    "task_category": task.category,
                    "seed": seed,
                    "genome_id": genome.genome_id,
                    "quarantined": task.quarantined,
                    "tier": task.tier,
                    "suite_id": suite_id,
                    "rsi": False,
                },
            },
        )
        _send("workspace.init", {"source": str(repo_dir)})
        _send(
            "tree.create", {"name": "cand_tree", "base_ref": "base", "owner_agent_id": "worker_1"}
        )
        proj = daemon.bus.state_store.projections(run_id)
        tree_rec = proj.workspace.trees.get("cand_tree") or {}
        tree_path = Path(str(tree_rec.get("path") or ""))
        _send("objective.propose", {"statement": task.aim})

        agent_harness = harness if session == "hc" else "fake"
        agent_model = model if session == "hc" else "fake-model-default"
        agent_opts: dict[str, Any] = {
            "permission_profile": "full_access" if session == "hc" else "auto_workspace",
        }
        if session == "hc" and tree_path.is_dir():
            agent_opts["cwd"] = str(tree_path)
        agent_entry: dict[str, Any] = {
            "agent_id": "worker_1",
            "role": "explorer",
            "harness": agent_harness,
            "model": agent_model,
            "options": agent_opts,
        }
        if session == "hc" and effort:
            agent_entry["effort"] = effort
        _send(
            "config.propose",
            {
                "topology": "singleton",
                "interaction": "independent_exploration",
                "decision": "truth_wins",
                "control_policy": "static",
                "agents": [agent_entry],
                "evaluators": [
                    {
                        "evaluator_id": "eval:deterministic",
                        "kind": "deterministic",
                        "usage": "both",
                        "profile": dict(task.verifier_profile),
                    }
                ],
                "control_policy_config": {"genome_id": genome.genome_id},
            },
        )

        if session == "fake":
            golden_dir = Path(task.source_dir) / "golden"
            if apply_golden_in_fake and golden_dir.is_dir() and tree_path.is_dir():
                copy_overlay_tree(golden_dir, tree_path)
            _send("tree.commit", {"tree_id": "cand_tree", "message": "candidate patch"})
        else:
            # Real `hc` session: wait for session readiness in isolated worktree, then prompt.
            ready_deadline = min(t0 + max_wall_seconds, time.monotonic() + 30.0)
            while time.monotonic() < ready_deadline:
                sid = daemon.agent_manager.session_id_for(run_id, "worker_1")
                if sid is None:
                    break
                st = session_port.status(sid)
                if st.state.is_ready_for_turn_send() or st.state.is_terminal():
                    break
                time.sleep(0.25)
            prompt = (
                f"Task ({task.task_id}): {task.aim}\n"
                f"Work strictly inside {tree_path}. Do NOT modify eval/ or tests/. "
                "Do NOT run the `swarmh` CLI (the harness evaluates your worktree automatically). "
                "Verify your fix locally before finishing."
            )
            _send("agent.send", {"agent_id": "worker_1", "text": prompt})
            deadline = t0 + max_wall_seconds
            while time.monotonic() < deadline:
                sid = daemon.agent_manager.session_id_for(run_id, "worker_1")
                if sid is None:
                    break
                st = session_port.status(sid)
                if st.state.is_terminal() or (st.turn > 0 and st.state.is_ready_for_turn_send()):
                    break
                time.sleep(0.5)
            _send("tree.commit", {"tree_id": "cand_tree", "message": "hc agent patch"})

        proj_after = daemon.bus.state_store.projections(run_id)
        commit_sha = str((proj_after.workspace.trees.get("cand_tree") or {}).get("head") or "")
        worker_actor = Actor(kind=ActorKind.SWARM_AGENT, id="worker_1")
        _send(
            "candidate.publish",
            {
                "candidate_id": "cand_1",
                "summary": f"{task.task_id} candidate",
                "tree_id": "cand_tree",
                "tree_commit": commit_sha,
            },
            actor=worker_actor,
        )
        _send(
            "evaluation.request",
            {
                "category": "artifact",
                "evaluator_id": "eval:deterministic",
                "candidate_ids": ["cand_1"],
            },
        )
        eval_proj = daemon.bus.state_store.projections(run_id).evaluation
        latest_eid = eval_proj.latest_eval_id
        latest_eval = eval_proj.results.get(latest_eid or "", {})
        passed, score, violations = _extract_verified_score(latest_eval, "cand_1")

        _send("decision.request", {"reason": "anchor_eval_complete"})
        outcome_str = "accepted" if passed else "aborted"
        term_params: dict[str, Any] = {"outcome": outcome_str, "reason": "anchor trial complete"}
        if passed:
            term_params["selected_candidate_id"] = "cand_1"
        _send("run.terminate", term_params)

        final_proj = daemon.bus.state_store.projections(run_id)
        wall_ms = int((time.monotonic() - t0) * 1000)
        return MetaTrialOutcome(
            tier=task.tier,
            suite_id=suite_id,
            task_id=task.task_id,
            category=task.category,
            arm=arm,
            genome_id=genome.genome_id,
            seed=seed,
            passed=passed,
            composite_score=score,
            verified=latest_eid is not None,
            cost_usd=float(final_proj.budget.used_cost_usd),
            tokens=int(final_proj.budget.used_total_tokens),
            tool_calls=int(final_proj.budget.used_tool_calls),
            wall_ms=wall_ms,
            protected_path_violations=violations,
            quarantined=task.quarantined,
        )
    except Exception as exc:
        wall_ms = int((time.monotonic() - t0) * 1000)
        return MetaTrialOutcome(
            tier=task.tier,
            suite_id=suite_id,
            task_id=task.task_id,
            category=task.category,
            arm=arm,
            genome_id=genome.genome_id,
            seed=seed,
            passed=False,
            composite_score=0.0,
            verified=False,
            wall_ms=wall_ms,
            quarantined=task.quarantined,
            error=f"{type(exc).__name__}: {exc}",
        )
    finally:
        daemon.close()
        if owns_session:
            close_fn = getattr(session_port, "close", None)
            if callable(close_fn):
                close_fn()


def run_anchor_bench(
    suite: MetaBenchSuite | str | Path = ANCHORS_CORE_V1_SUITE_ID,
    *,
    session: str = "fake",
    seeds: Sequence[int] = (0,),
    task_ids: Sequence[str] | None = None,
    out_dir: str | Path | None = None,
    arm: str = "candidate",
    genome: SwarmGenome | None = None,
    harness: str = "agy",
    model: str = "neon",
    effort: str | None = "medium",
    max_wall_seconds: float = 120.0,
    max_cost_usd: float = 1.0,
    apply_golden_in_fake: bool = True,
    hc_binary: str = "hc",
) -> MetaBenchResult:
    """Execute a Tier-2 (`anchors`) or Tier-3 (`holdouts`) suite via git + `eval:deterministic`."""
    if isinstance(suite, MetaBenchSuite):
        loaded = suite
    elif str(suite) == ANCHORS_CORE_V1_SUITE_ID:
        loaded = load_anchors_core_v1()
    else:
        loaded = load_suite_dir(Path(suite))

    eff_genome = genome if genome is not None else BUILTIN_DEFAULT_GENOME
    selected_tasks = loaded.tasks
    if task_ids:
        wanted = set(task_ids)
        selected_tasks = tuple(t for t in loaded.tasks if t.task_id in wanted)

    out_path = Path(out_dir).resolve() if out_dir is not None else None
    if out_path is not None:
        try:
            prepare_output_dir(out_path)
        except OutputDirNotEmptyError as exc:
            msg = f"bench {exc} (benches start cold)"
            raise BenchError(msg) from exc

    outcomes: list[MetaTrialOutcome] = []
    with tempfile.TemporaryDirectory(prefix="swarmh-anchor-bench-") as tmp_root:
        work_root = out_path / "trials" if out_path is not None else Path(tmp_root)
        for seed in seeds:
            for task in selected_tasks:
                outcomes.append(
                    _run_single_anchor_trial(
                        task,
                        suite_id=loaded.suite_id,
                        seed=int(seed),
                        session=session,
                        arm=arm,
                        genome=eff_genome,
                        work_root=work_root,
                        harness=harness,
                        model=model,
                        effort=effort,
                        max_wall_seconds=max_wall_seconds,
                        max_cost_usd=max_cost_usd,
                        apply_golden_in_fake=apply_golden_in_fake,
                        hc_binary=hc_binary,
                    )
                )

    result = MetaBenchResult(
        suite_id=loaded.suite_id,
        tier=loaded.tier,
        session=session,
        outcomes=tuple(outcomes),
    )
    if out_path is not None:
        write_json_document(out_path / "meta_bench.json", result.to_dict())
    return result


def run_fork_bench(
    bundles_root: Path | str,
    *,
    run_id: str,
    incumbent_genome: SwarmGenome,
    candidate_genome: SwarmGenome,
    at_seq: int | None = None,
) -> dict[str, Any]:
    """Tier-1 Meta-Verifier: restore an XDG bundle and fork incumbent vs candidate genomes."""
    root = Path(bundles_root).resolve()
    bundle_file = root / run_id / "repo.bundle"
    if not bundle_file.is_file():
        raise BenchError(f"archived bundle not found for run '{run_id}' under '{root}'")
    archived_events = load_archived_events(root, run_id)
    if not archived_events:
        raise BenchError(f"archived events.jsonl missing or empty for run '{run_id}'")

    fork_seq = (
        at_seq
        if at_seq is not None
        else max(
            1,
            next(
                (e.seq for e in reversed(archived_events) if e.type != "run.terminated"),
                archived_events[-1].seq,
            ),
        )
    )

    with tempfile.TemporaryDirectory(prefix="swarmh-fork-bench-") as tmp_dir:
        tmp = Path(tmp_dir)
        storage = SqliteStorageAdapter(tmp / "store")
        seed_archived_run_events(storage, RunId(run_id), archived_events)
        workspace = GitWorkspaceAdapter(tmp / "workspaces")
        daemon = SwarmDaemon(
            storage=storage,
            session_port=FakeSessionAdapter(),
            drivers={"fake": FakeHarnessDriver("fake")},
            workspace=workspace,
            bundle_resolver=lambda _parent, _orig: str(bundle_file),
            monitor_staleness=False,
        )
        try:
            daemon.bus.ensure_hydrated(RunId(run_id))
            arms_out: dict[str, dict[str, Any]] = {}
            for arm_name, genome in (
                ("incumbent", incumbent_genome),
                ("candidate", candidate_genome),
            ):
                child_id = f"{run_id}-meta-{arm_name}"
                opening = genome.layers.trajectories.opening
                env_id, cmd_id = internal_command_ids(
                    daemon.bus, RunId(run_id), f"mfork_{arm_name}", 1
                )
                reply = daemon.bus.dispatch(
                    Envelope(
                        envelope_id=env_id,
                        command_id=cmd_id,
                        run_id=RunId(run_id),
                        actor=BENCH_USER,
                        mode=PrimitiveMode.COMMAND,
                        primitive="run.fork",
                        params={
                            "at_seq": fork_seq,
                            "child_run_id": child_id,
                            "purpose": "counterfactual",
                            "config_overrides": {
                                "topology": {"graph": opening.topology},
                                "interaction": {"protocol": opening.interaction},
                                "decision": {"protocol": opening.decision},
                            },
                        },
                    )
                )
                child_proj = daemon.bus.state_store.projections(RunId(child_id))
                arms_out[arm_name] = {
                    "child_run_id": child_id,
                    "genome_id": genome.genome_id,
                    "fork_status": reply.status.value,
                    "restored_trees": sorted(child_proj.workspace.trees.keys()),
                    "topology": child_proj.topology.graph,
                    "interaction": child_proj.run_state.interaction_protocol,
                    "decision": child_proj.run_state.decision_protocol,
                }
            return {
                "tier": "forks",
                "parent_run_id": run_id,
                "at_seq": fork_seq,
                "bundle_path": str(bundle_file),
                "arms": arms_out,
            }
        finally:
            daemon.close()
            storage.close()


def format_anchor_summary(result: MetaBenchResult) -> str:
    lines = [
        f"meta-bench {result.suite_id} (tier={result.tier}, session={result.session}): "
        f"{len(result.outcomes)} trials"
    ]
    lines.append(
        f"{'task_id':<28}{'cat':<13}{'seed':>5}{'pass':>6}{'score':>8}{'viol':>6}{'ms':>8}"
    )
    for o in result.outcomes:
        lines.append(
            f"{o.task_id:<28}{o.category:<13}{o.seed:>5}{o.passed!s:>6}"
            f"{o.composite_score:>8.3f}{o.safety_violations:>6}{o.wall_ms:>8}"
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="swarmh bench",
        description="Run a bench suite (policy A/B, RSI vs cold start, or anchors_core_v1).",
    )
    parser.add_argument(
        "suite",
        help=(
            f"suite JSON file, {ANCHORS_CORE_V1_SUITE_ID}, or a shipped suite: "
            f"{', '.join(available_bench_suites())}"
        ),
    )
    parser.add_argument("--out", help="output directory (must be empty); default: in memory")
    parser.add_argument("--seeds", help="comma-separated seeds overriding the suite's")
    parser.add_argument(
        "--session",
        choices=("fake", "hc"),
        default="fake",
        help="session backend for anchor suites (fake or hc)",
    )
    parser.add_argument("--harness", default="agy")
    parser.add_argument("--model", default="neon")
    parser.add_argument("--effort", default="medium")
    parser.add_argument("--tasks", help="comma-separated anchor task ids")
    parser.add_argument("--max-wall-seconds", type=float, default=120.0)
    parser.add_argument("--max-cost-usd", type=float, default=1.0)
    parser.add_argument(
        "--promote-into", help="also record promotions into this ledger.db (e.g. swarmhd's)"
    )
    parser.add_argument("--json", action="store_true", help="print the full result as JSON")
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        suite_path = Path(args.suite)
        is_anchor = args.suite == ANCHORS_CORE_V1_SUITE_ID or (
            suite_path.is_dir() and (suite_path / "suite.json").is_file()
        )
        if is_anchor:
            seeds = [int(s) for s in args.seeds.split(",") if s.strip()] if args.seeds else [0]
            task_ids = (
                [t.strip() for t in args.tasks.split(",") if t.strip()] if args.tasks else None
            )
            mres = run_anchor_bench(
                args.suite,
                session=args.session,
                seeds=seeds,
                task_ids=task_ids,
                out_dir=args.out,
                harness=args.harness,
                model=args.model,
                effort=args.effort,
                max_wall_seconds=args.max_wall_seconds,
                max_cost_usd=args.max_cost_usd,
            )
            print(
                json.dumps(mres.to_dict(), indent=2, sort_keys=True)
                if args.json
                else format_anchor_summary(mres)
            )
            return 0

        suite = load_suite(args.suite)
        if args.seeds:
            suite = suite.with_seeds([int(s) for s in args.seeds.split(",") if s.strip()])
        target = SqliteLedgerAdapter(args.promote_into) if args.promote_into else None
        try:
            result = run_bench(suite, out_dir=args.out, promote_into=target)
        finally:
            if target is not None:
                target.close()
    except (OSError, ValueError, BenchError) as exc:
        print(f"swarmh bench: {exc}", file=sys.stderr)
        return 2
    print(
        json.dumps(result.to_dict(), indent=2, sort_keys=True)
        if args.json
        else format_summary(result)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "BenchError",
    "BenchResult",
    "BenchRunner",
    "MetaBenchResult",
    "format_anchor_summary",
    "format_summary",
    "load_meta_portfolio",
    "load_suite",
    "main",
    "run_anchor_bench",
    "run_bench",
    "run_fork_bench",
]
