"""`swarm bench` model: suites, deterministic trials, comparable records, promotion (M10-T4).

arch §13.5: "A `swarm bench` runner executes task suites across policy A vs B, or RSI-enabled
vs cold-start, with fixed seeds and base commits, promoting lessons/priors to defaults only
when verified pass-rate or score-per-dollar improves."

This module is pure: it parses a suite, expands it into an ordered trial plan, simulates the
scripted task deterministically from `(seed, task, pairing)`, turns a run's ledger entry into
a `BenchRecord`, compares arms and decides promotions. Driving the runs through the bus is the
composition root's job (`core/daemon/bench.py`).

Reproducibility contract: the same suite and seeds produce byte-identical records. Records hold
no wall-clock data: `wall_ms` comes from the run's injected clock.
"""

from __future__ import annotations

import hashlib
import json
import random
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from swarm_harness.core.domain import (
    LedgerColumn,
    PromotionRow,
    RunLedgerEntry,
    transition_signature,
)
from swarm_harness.core.learning.taxonomy import normalize_category

BENCH_SCHEMA_VERSION = 1


class BenchSuiteError(ValueError):
    """A suite file is malformed."""


def _req(data: Mapping[str, Any], key: str, where: str) -> Any:
    if key not in data:
        msg = f"{where}: missing '{key}'"
        raise BenchSuiteError(msg)
    return data[key]


@dataclass(frozen=True, slots=True)
class PairingProfile:
    """How one `harness/model` pairing performs on a scripted task (the fake's ground truth)."""

    composite: float = 0.5
    pass_probability: float = 1.0
    tokens: int = 1000
    cost_usd: float = 0.01

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PairingProfile:
        return cls(
            composite=float(data.get("composite", 0.5)),
            pass_probability=float(data.get("pass_probability", 1.0)),
            tokens=int(data.get("tokens", 1000)),
            cost_usd=float(data.get("cost_usd", 0.01)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "composite": self.composite,
            "pass_probability": self.pass_probability,
            "tokens": self.tokens,
            "cost_usd": self.cost_usd,
        }


@dataclass(frozen=True, slots=True)
class BenchPolicy:
    """A named run configuration: the `(topology, interaction, decision)` tuple and a roster."""

    name: str
    topology: str
    interaction: str
    decision: str
    agents: tuple[Mapping[str, Any], ...]
    decision_config: Mapping[str, Any] = field(default_factory=dict)
    interaction_config: Mapping[str, Any] = field(default_factory=dict)

    @property
    def signature(self) -> str:
        return transition_signature(self.topology, self.interaction, self.decision)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BenchPolicy:
        name = str(_req(data, "name", "policy"))
        agents = _req(data, "agents", f"policy '{name}'")
        if not isinstance(agents, list) or not agents:
            msg = f"policy '{name}': 'agents' must be a non-empty list"
            raise BenchSuiteError(msg)
        roster: list[Mapping[str, Any]] = []
        for a in agents:
            if not isinstance(a, Mapping) or not {"agent_id", "harness", "model"} <= set(a):
                msg = f"policy '{name}': each agent needs agent_id, harness, model"
                raise BenchSuiteError(msg)
            roster.append(
                {
                    "agent_id": str(a["agent_id"]),
                    "harness": str(a["harness"]),
                    "model": str(a["model"]),
                }
            )
        if len({a["agent_id"] for a in roster}) != len(roster):
            msg = f"policy '{name}': duplicate agent_id"
            raise BenchSuiteError(msg)
        return cls(
            name=name,
            topology=str(_req(data, "topology", f"policy '{name}'")),
            interaction=str(_req(data, "interaction", f"policy '{name}'")),
            decision=str(_req(data, "decision", f"policy '{name}'")),
            agents=tuple(roster),
            decision_config=dict(data.get("decision_config") or {}),
            interaction_config=dict(data.get("interaction_config") or {}),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "topology": self.topology,
            "interaction": self.interaction,
            "decision": self.decision,
            "agents": [dict(a) for a in self.agents],
            "decision_config": dict(self.decision_config),
            "interaction_config": dict(self.interaction_config),
        }


@dataclass(frozen=True, slots=True)
class BenchTask:
    task_id: str
    task_category: str
    aim: str
    base_commit: str
    pairings: Mapping[str, PairingProfile]
    default: PairingProfile = field(default_factory=PairingProfile)
    noise: float = 0.05

    def profile(self, harness: str, model: str) -> PairingProfile:
        return self.pairings.get(f"{harness}/{model}", self.default)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BenchTask:
        tid = str(_req(data, "task_id", "task"))
        raw_pairings = data.get("pairings") or {}
        if not isinstance(raw_pairings, Mapping):
            msg = f"task '{tid}': 'pairings' must be an object keyed by 'harness/model'"
            raise BenchSuiteError(msg)
        return cls(
            task_id=tid,
            task_category=normalize_category(str(_req(data, "task_category", f"task '{tid}'"))),
            aim=str(_req(data, "aim", f"task '{tid}'")),
            base_commit=str(_req(data, "base_commit", f"task '{tid}'")),
            pairings={str(k): PairingProfile.from_dict(v) for k, v in raw_pairings.items()},
            default=PairingProfile.from_dict(data.get("default") or {}),
            noise=float(data.get("noise", 0.05)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "task_category": self.task_category,
            "aim": self.aim,
            "base_commit": self.base_commit,
            "pairings": {k: v.to_dict() for k, v in sorted(self.pairings.items())},
            "default": self.default.to_dict(),
            "noise": self.noise,
        }


@dataclass(frozen=True, slots=True)
class BenchArm:
    name: str
    policy: str
    rsi: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "policy": self.policy, "rsi": self.rsi}


@dataclass(frozen=True, slots=True)
class BenchSuite:
    suite_id: str
    policies: Mapping[str, BenchPolicy]
    tasks: tuple[BenchTask, ...]
    arms: tuple[BenchArm, ...]
    seeds: tuple[int, ...]
    baseline: str
    treatment: str
    exploration_rate: float = 0.1
    min_improvement: float = 0.0

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BenchSuite:
        suite_id = str(_req(data, "suite_id", "suite"))
        raw_policies = _req(data, "policies", "suite")
        if not isinstance(raw_policies, list) or not raw_policies:
            msg = "suite: 'policies' must be a non-empty list"
            raise BenchSuiteError(msg)
        policies = {p.name: p for p in (BenchPolicy.from_dict(x) for x in raw_policies)}
        if len(policies) != len(raw_policies):
            msg = "suite: policy names must be unique"
            raise BenchSuiteError(msg)
        raw_tasks = _req(data, "tasks", "suite")
        if not isinstance(raw_tasks, list) or not raw_tasks:
            msg = "suite: 'tasks' must be a non-empty list"
            raise BenchSuiteError(msg)
        tasks = tuple(BenchTask.from_dict(t) for t in raw_tasks)
        if len({t.task_id for t in tasks}) != len(tasks):
            msg = "suite: task ids must be unique"
            raise BenchSuiteError(msg)
        raw_arms = _req(data, "arms", "suite")
        if not isinstance(raw_arms, list) or len(raw_arms) < 2:
            msg = "suite: 'arms' must list at least two arms (A vs B, or cold vs rsi)"
            raise BenchSuiteError(msg)
        arms = tuple(
            BenchArm(
                name=str(_req(a, "name", "arm")),
                policy=str(_req(a, "policy", "arm")),
                rsi=bool(a.get("rsi", False)),
            )
            for a in raw_arms
        )
        names = [a.name for a in arms]
        if len(set(names)) != len(names):
            msg = "suite: arm names must be unique"
            raise BenchSuiteError(msg)
        for arm in arms:
            if arm.policy not in policies:
                msg = f"arm '{arm.name}': unknown policy '{arm.policy}'"
                raise BenchSuiteError(msg)
        seeds = tuple(int(s) for s in data.get("seeds", (0, 1, 2)))
        if not seeds or len(set(seeds)) != len(seeds):
            msg = "suite: 'seeds' must be a non-empty list of distinct integers"
            raise BenchSuiteError(msg)
        compare = data.get("compare") or {}
        baseline = str(compare.get("baseline", arms[0].name))
        treatment = str(compare.get("treatment", arms[1].name))
        for role, arm_name in (("baseline", baseline), ("treatment", treatment)):
            if arm_name not in names:
                msg = f"suite: compare.{role} '{arm_name}' is not an arm"
                raise BenchSuiteError(msg)
        if baseline == treatment:
            msg = "suite: baseline and treatment must differ"
            raise BenchSuiteError(msg)
        return cls(
            suite_id=suite_id,
            policies=policies,
            tasks=tasks,
            arms=arms,
            seeds=seeds,
            baseline=baseline,
            treatment=treatment,
            exploration_rate=float(data.get("exploration_rate", 0.1)),
            min_improvement=float(data.get("min_improvement", 0.0)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "suite_id": self.suite_id,
            "policies": [self.policies[k].to_dict() for k in sorted(self.policies)],
            "tasks": [t.to_dict() for t in self.tasks],
            "arms": [a.to_dict() for a in self.arms],
            "seeds": list(self.seeds),
            "compare": {"baseline": self.baseline, "treatment": self.treatment},
            "exploration_rate": self.exploration_rate,
            "min_improvement": self.min_improvement,
        }

    def with_seeds(self, seeds: Sequence[int]) -> BenchSuite:
        data = self.to_dict()
        data["seeds"] = list(seeds)
        return BenchSuite.from_dict(data)

    @property
    def bench_id(self) -> str:
        """Content address of the suite (incl. seeds): same suite, same id, same run ids."""
        canon = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))
        return f"{self.suite_id}-{hashlib.sha256(canon.encode('utf-8')).hexdigest()[:10]}"

    def policy_by_signature(self, signature: str) -> BenchPolicy | None:
        for name in sorted(self.policies):
            if self.policies[name].signature == signature:
                return self.policies[name]
        return None

    @property
    def signatures(self) -> tuple[str, ...]:
        return tuple(sorted({p.signature for p in self.policies.values()}))


@dataclass(frozen=True, slots=True)
class BenchTrial:
    index: int
    bench_id: str
    task: BenchTask
    arm: BenchArm
    seed: int

    @property
    def run_id(self) -> str:
        return f"bench-{self.bench_id}-{self.task.task_id}-{self.arm.name}-s{self.seed}"


def plan_trials(suite: BenchSuite) -> tuple[BenchTrial, ...]:
    """Seed-major order: every arm of a (seed, task) runs before the next seed.

    RSI arms therefore learn only from earlier seeds' finished runs, the same for every arm.
    """
    trials: list[BenchTrial] = []
    for seed in suite.seeds:
        for task in suite.tasks:
            for arm in suite.arms:
                trials.append(BenchTrial(len(trials), suite.bench_id, task, arm, seed))
    return tuple(trials)


@dataclass(frozen=True, slots=True)
class SimulatedCandidate:
    agent_id: str
    candidate_id: str
    composite: float
    constraints_ok: bool
    tokens: int
    cost_usd: float


def simulate_candidates(
    task: BenchTask, seed: int, agents: Sequence[Mapping[str, Any]]
) -> tuple[SimulatedCandidate, ...]:
    """Deterministic ground truth for each agent's candidate: `f(seed, task, agent, pairing)`.

    The noise draw depends on the agent and pairing, not on the arm, so two arms that field the
    same pairing on the same seed face the same candidate (a paired comparison).
    """
    out: list[SimulatedCandidate] = []
    for agent in agents:
        harness, model = str(agent["harness"]), str(agent["model"])
        prof = task.profile(harness, model)
        rng = random.Random(f"{seed}:{task.task_id}:{agent['agent_id']}:{harness}/{model}")
        composite = min(1.0, max(0.0, prof.composite + rng.gauss(0.0, task.noise)))
        passed = rng.random() < prof.pass_probability
        out.append(
            SimulatedCandidate(
                agent_id=str(agent["agent_id"]),
                candidate_id=f"cand-{agent['agent_id']}",
                composite=round(composite, 6),
                constraints_ok=passed,
                tokens=prof.tokens,
                cost_usd=prof.cost_usd,
            )
        )
    return tuple(out)


# -- records -------------------------------------------------------------------------------------

BENCH_RECORD_COLUMNS: tuple[LedgerColumn, ...] = (
    LedgerColumn("bench_id", "text"),
    LedgerColumn("trial", "integer"),
    LedgerColumn("task_id", "text"),
    LedgerColumn("task_category", "text"),
    LedgerColumn("arm", "text"),
    LedgerColumn("seed", "integer"),
    LedgerColumn("base_commit", "text"),
    LedgerColumn("run_id", "text"),
    LedgerColumn("policy", "text"),
    LedgerColumn("transition", "text"),
    LedgerColumn("rsi", "integer"),
    LedgerColumn("explored", "integer"),
    LedgerColumn("adopted", "text"),
    LedgerColumn("outcome", "text", True),
    LedgerColumn("passed", "integer"),
    LedgerColumn("score", "real"),
    LedgerColumn("constraints_ok", "integer", True),
    LedgerColumn("cost_usd", "real"),
    LedgerColumn("tokens", "integer"),
    LedgerColumn("wall_ms", "integer", True),
)


@dataclass(frozen=True, slots=True)
class BenchRecord:
    bench_id: str
    trial: int
    task_id: str
    task_category: str
    arm: str
    seed: int
    base_commit: str
    run_id: str
    policy: str
    transition: str
    rsi: bool
    explored: bool
    adopted: str  # JSON list of "kind:ref_id"
    outcome: str | None
    passed: bool
    score: float  # deliverable score: the verified selection's composite, 0.0 unless passed
    constraints_ok: bool | None
    cost_usd: float
    tokens: int
    wall_ms: int | None

    def to_row(self) -> dict[str, Any]:
        row: dict[str, Any] = {}
        for col in BENCH_RECORD_COLUMNS:
            value = getattr(self, col.name)
            row[col.name] = int(value) if isinstance(value, bool) else value
        return row

    def adopted_refs(self) -> tuple[tuple[str, str], ...]:
        refs: list[tuple[str, str]] = []
        for raw in json.loads(self.adopted):
            kind, _, ref = str(raw).partition(":")
            refs.append((kind, ref))
        return tuple(refs)


def make_record(
    trial: BenchTrial,
    entry: RunLedgerEntry,
    *,
    policy: str,
    explored: bool,
) -> BenchRecord:
    run = entry.run
    adopted = sorted(f"{a.kind}:{a.ref_id}" for a in entry.adoptions)
    first = run.trajectory_signature.split(">")[0] if run.trajectory_signature else ""
    return BenchRecord(
        bench_id=trial.bench_id,
        trial=trial.index,
        task_id=trial.task.task_id,
        task_category=run.task_category,
        arm=trial.arm.name,
        seed=trial.seed,
        base_commit=trial.task.base_commit,
        run_id=run.run_id,
        policy=policy,
        transition=first,
        rsi=trial.arm.rsi,
        explored=explored,
        adopted=json.dumps(adopted),
        outcome=run.outcome,
        passed=run.passed,
        score=float(run.final_best_score or 0.0) if run.passed else 0.0,
        constraints_ok=run.constraints_ok,
        cost_usd=run.total_cost_usd,
        tokens=run.total_tokens,
        wall_ms=run.total_wall_ms,
    )


# -- comparison & promotion ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ArmSummary:
    arm: str
    trials: int
    passes: int
    pass_rate: float
    mean_score: float
    total_cost_usd: float
    score_per_usd: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm": self.arm,
            "trials": self.trials,
            "passes": self.passes,
            "pass_rate": self.pass_rate,
            "mean_score": self.mean_score,
            "total_cost_usd": self.total_cost_usd,
            "score_per_usd": self.score_per_usd,
        }


def summarize(arm: str, records: Sequence[BenchRecord]) -> ArmSummary:
    """Verified-only metrics: score counts only for passed runs (verified and constraint-ok)."""
    mine = [r for r in records if r.arm == arm]
    passes = sum(1 for r in mine if r.passed)
    verified_score = sum(r.score for r in mine if r.passed)
    cost = round(sum(r.cost_usd for r in mine), 10)
    n = len(mine)
    return ArmSummary(
        arm=arm,
        trials=n,
        passes=passes,
        pass_rate=round(passes / n, 10) if n else 0.0,
        mean_score=round(verified_score / n, 10) if n else 0.0,
        total_cost_usd=cost,
        score_per_usd=round(verified_score / cost, 10) if cost > 0 else None,
    )


@dataclass(frozen=True, slots=True)
class BenchComparison:
    baseline: ArmSummary
    treatment: ArmSummary
    paired_score_delta: float  # mean over (task, seed) of treatment - baseline verified score
    pairs: int
    improved_metric: str | None  # "pass_rate" | "score_per_usd" | None
    arms: tuple[ArmSummary, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline": self.baseline.to_dict(),
            "treatment": self.treatment.to_dict(),
            "paired_score_delta": self.paired_score_delta,
            "pairs": self.pairs,
            "improved_metric": self.improved_metric,
            "arms": [a.to_dict() for a in self.arms],
        }


def compare(
    records: Sequence[BenchRecord],
    baseline: str,
    treatment: str,
    *,
    min_improvement: float = 0.0,
) -> BenchComparison:
    """Treatment improves iff its verified pass rate is higher, or it is not lower and its
    score per dollar beats the baseline's by more than `min_improvement` (relative)."""
    base = summarize(baseline, records)
    treat = summarize(treatment, records)
    by_key: dict[tuple[str, int], dict[str, BenchRecord]] = {}
    for r in records:
        by_key.setdefault((r.task_id, r.seed), {})[r.arm] = r
    diffs = [
        (pair[treatment].score if pair[treatment].passed else 0.0)
        - (pair[baseline].score if pair[baseline].passed else 0.0)
        for pair in by_key.values()
        if baseline in pair and treatment in pair
    ]
    improved: str | None = None
    if treat.pass_rate > base.pass_rate:
        improved = "pass_rate"
    elif (
        treat.pass_rate >= base.pass_rate
        and treat.score_per_usd is not None
        and (
            base.score_per_usd is None
            or treat.score_per_usd > base.score_per_usd * (1.0 + min_improvement)
        )
        and treat.passes > 0
    ):
        improved = "score_per_usd"
    arms = sorted({r.arm for r in records})
    return BenchComparison(
        baseline=base,
        treatment=treat,
        paired_score_delta=round(statistics.fmean(diffs), 10) if diffs else 0.0,
        pairs=len(diffs),
        improved_metric=improved,
        arms=tuple(summarize(a, records) for a in arms),
    )


def promotions_for(
    bench_id: str,
    comparison: BenchComparison,
    records: Sequence[BenchRecord],
) -> tuple[PromotionRow, ...]:
    """Priors/lessons adopted by passing treatment runs, when the treatment improved.

    Nothing is promoted without a measured improvement, and only items that were actually
    adopted in a treatment run that passed (independently verified) are eligible.
    """
    metric = comparison.improved_metric
    if metric is None:
        return ()
    if metric == "pass_rate":
        before, after = comparison.baseline.pass_rate, comparison.treatment.pass_rate
    else:
        before = comparison.baseline.score_per_usd or 0.0
        after = comparison.treatment.score_per_usd or 0.0
    refs = sorted(
        {
            ref
            for r in records
            if r.arm == comparison.treatment.arm and r.passed
            for ref in r.adopted_refs()
        }
    )
    return tuple(
        PromotionRow(
            promotion_id=f"{bench_id}:{kind}:{ref_id}",
            bench_id=bench_id,
            kind=kind,
            ref_id=ref_id,
            metric=metric,
            baseline=round(before, 10),
            treatment=round(after, 10),
            delta=round(after - before, 10),
        )
        for kind, ref_id in refs
    )


__all__ = [
    "BENCH_RECORD_COLUMNS",
    "BENCH_SCHEMA_VERSION",
    "ArmSummary",
    "BenchArm",
    "BenchComparison",
    "BenchPolicy",
    "BenchRecord",
    "BenchSuite",
    "BenchSuiteError",
    "BenchTask",
    "BenchTrial",
    "PairingProfile",
    "SimulatedCandidate",
    "compare",
    "make_record",
    "plan_trials",
    "promotions_for",
    "simulate_candidates",
    "summarize",
]
