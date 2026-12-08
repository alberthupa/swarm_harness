"""`swarm bench` runner: drive a suite's trials through the real bus on fakes (M10-T4, ADR 0020).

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

Usage: `python -m swarm_harness.core.daemon.bench SUITE.json --out DIR` (or `swarm bench`).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from swarm_harness.adapters.evaluator_fake import FakeEvaluatorAdapter
from swarm_harness.adapters.export_tabular import (
    CsvTableWriter,
    OutputDirNotEmptyError,
    prepare_output_dir,
    write_json_document,
)
from swarm_harness.adapters.harness_fake import FakeHarnessDriver
from swarm_harness.adapters.session_fake import FakeSessionAdapter
from swarm_harness.adapters.storage_memory import InMemoryLedgerAdapter, InMemoryStorageAdapter
from swarm_harness.adapters.storage_sqlite import SqliteLedgerAdapter, SqliteStorageAdapter
from swarm_harness.core.daemon.learning import LearningConfig
from swarm_harness.core.daemon.runtime import SwarmDaemon
from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandReply,
    CommandStatus,
    Envelope,
    IntakeAdvice,
    LedgerPort,
    PrimitiveMode,
    PromotionRow,
    RunId,
    StoragePort,
)
from swarm_harness.core.kernel import ManualClock, internal_command_ids
from swarm_harness.core.learning import (
    BENCH_RECORD_COLUMNS,
    BENCH_SCHEMA_VERSION,
    BenchComparison,
    BenchPolicy,
    BenchRecord,
    BenchSuite,
    BenchTrial,
    DistillerConfig,
    RetrievalConfig,
    compare,
    make_record,
    plan_trials,
    promotions_for,
    simulate_candidates,
)
from swarm_harness.presets import available_bench_suites, load_bench_suite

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


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="swarm bench",
        description="Run a bench suite (policy A vs B, or RSI vs cold start) on fakes.",
    )
    parser.add_argument(
        "suite",
        help=f"suite JSON file, or a shipped suite: {', '.join(available_bench_suites())}",
    )
    parser.add_argument("--out", help="output directory (must be empty); default: in memory")
    parser.add_argument("--seeds", help="comma-separated seeds overriding the suite's")
    parser.add_argument(
        "--promote-into", help="also record promotions into this ledger.db (e.g. swarmd's)"
    )
    parser.add_argument("--json", action="store_true", help="print the full result as JSON")
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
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
        print(f"swarm bench: {exc}", file=sys.stderr)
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
    "format_summary",
    "load_suite",
    "main",
    "run_bench",
]
