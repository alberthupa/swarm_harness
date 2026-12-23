"""3-tier Frozen Meta-Verifier portfolio & holdout quarantine redaction (M15, ADR 0026).

Three explicit evaluation tiers:
- Tier 1 (`forks`): historical failed/stalled/escalated runs archived in
  `$SWARMH_LEARNING_HOME/bundles/<run_id>/`, counterfactually forked at `at_seq`.
- Tier 2 (`anchors`): frozen in-repo `anchors_core_v1` (5 compact git-repo tasks with
  SHA-256-pinned `eval/` verification scripts) plus any installed suites in
  `$SWARMH_LEARNING_HOME/suites/anchors/`.
- Tier 3 (`holdouts`): quarantined suites in `$SWARMH_LEARNING_HOME/suites/holdouts/`
  (`quarantined: true`), strictly redacted from `swarm_agent` and `operator` wire calls.

Pure learning module: imports only `swarmh.core.domain` + stdlib; zero filesystem writes.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from types import MappingProxyType
from typing import Any

from swarmh.core.domain import ActorKind

BENCH_TIERS: tuple[str, ...] = ("forks", "anchors", "holdouts")
ANCHORS_CORE_V1_SUITE_ID = "anchors_core_v1"
REDACTED_MARKER = "[REDACTED:quarantined_holdout]"
_NON_USER_REDACTED_ACTORS: frozenset[ActorKind] = frozenset(
    {ActorKind.SWARM_AGENT, ActorKind.OPERATOR}
)


def _freeze_mapping(data: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if not data:
        return MappingProxyType({})
    if isinstance(data, MappingProxyType):
        return data
    return MappingProxyType(copy.deepcopy(dict(data)))


@dataclass(frozen=True, slots=True)
class AnchorTaskSpec:
    """One self-contained git-repo task in a Tier-2 (`anchors`) or Tier-3 (`holdouts`) suite."""

    task_id: str
    category: str
    aim: str
    eval_script: str
    eval_sha256: str
    verifier_profile: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    tier: str = "anchors"
    quarantined: bool = False
    source_dir: str | None = None

    def __post_init__(self) -> None:
        if self.tier not in {"anchors", "holdouts"}:
            msg = f"AnchorTaskSpec.tier must be 'anchors' or 'holdouts', got '{self.tier}'"
            raise ValueError(msg)
        object.__setattr__(self, "verifier_profile", _freeze_mapping(self.verifier_profile))
        if self.tier == "holdouts":
            object.__setattr__(self, "quarantined", True)

    def to_dict(self, *, redacted: bool = False) -> dict[str, Any]:
        if redacted and self.quarantined:
            return {
                "task_id": REDACTED_MARKER,
                "category": self.category,
                "tier": self.tier,
                "quarantined": True,
                "aim": REDACTED_MARKER,
                "eval_script": REDACTED_MARKER,
                "source_dir": None,
                "verifier_profile": None,
            }
        return {
            "task_id": self.task_id,
            "category": self.category,
            "aim": self.aim,
            "eval_script": self.eval_script,
            "eval_sha256": self.eval_sha256,
            "verifier_profile": copy.deepcopy(dict(self.verifier_profile)),
            "tier": self.tier,
            "quarantined": self.quarantined,
            "source_dir": self.source_dir,
        }

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        tier: str = "anchors",
        quarantined: bool = False,
        source_dir: str | None = None,
    ) -> AnchorTaskSpec:
        eff_tier = str(data.get("tier", tier))
        eff_quarantined = bool(data.get("quarantined", quarantined)) or eff_tier == "holdouts"
        return cls(
            task_id=str(data["task_id"]),
            category=str(data.get("category", "general")),
            aim=str(data["aim"]),
            eval_script=str(data["eval_script"]),
            eval_sha256=str(data["eval_sha256"]),
            verifier_profile=dict(data.get("verifier_profile") or {}),
            tier=eff_tier,
            quarantined=eff_quarantined,
            source_dir=source_dir if source_dir is not None else data.get("source_dir"),
        )


@dataclass(frozen=True, slots=True)
class ForkTaskSpec:
    """One Tier-1 historical run archived in `$SWARMH_LEARNING_HOME/bundles/<run_id>/`."""

    run_id: str
    at_seq: int
    category: str
    aim: str
    bundle_path: str
    events_path: str
    outcome: str = ""
    tier: str = "forks"
    quarantined: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "at_seq": self.at_seq,
            "category": self.category,
            "aim": self.aim,
            "bundle_path": self.bundle_path,
            "events_path": self.events_path,
            "outcome": self.outcome,
            "tier": self.tier,
            "quarantined": self.quarantined,
        }


@dataclass(frozen=True, slots=True)
class MetaBenchSuite:
    """One named suite of tasks within Tier 2 (`anchors`) or Tier 3 (`holdouts`)."""

    suite_id: str
    tier: str
    quarantined: bool
    tasks: tuple[AnchorTaskSpec, ...] = ()
    version: int = 1
    source_dir: str | None = None

    def __post_init__(self) -> None:
        if self.tier not in {"anchors", "holdouts"}:
            msg = f"MetaBenchSuite.tier must be 'anchors' or 'holdouts', got '{self.tier}'"
            raise ValueError(msg)
        if self.tier == "holdouts":
            object.__setattr__(self, "quarantined", True)

    def to_dict(self, *, redacted: bool = False) -> dict[str, Any]:
        if redacted and self.quarantined:
            return {
                "suite_id": REDACTED_MARKER,
                "tier": self.tier,
                "quarantined": True,
                "version": self.version,
                "task_count": len(self.tasks),
                "tasks": [],
                "redacted": True,
            }
        return {
            "suite_id": self.suite_id,
            "tier": self.tier,
            "quarantined": self.quarantined,
            "version": self.version,
            "task_count": len(self.tasks),
            "tasks": [t.to_dict(redacted=redacted) for t in self.tasks],
            "source_dir": self.source_dir,
        }


@dataclass(frozen=True, slots=True)
class MetaBenchPortfolio:
    """All 3 frozen Meta-Verifier tiers: `forks`, `anchors`, and quarantined `holdouts`."""

    forks: tuple[ForkTaskSpec, ...] = ()
    anchors: tuple[MetaBenchSuite, ...] = ()
    holdouts: tuple[MetaBenchSuite, ...] = ()

    def to_dict(self, *, actor_kind: ActorKind = ActorKind.USER) -> dict[str, Any]:
        redacted = actor_kind in _NON_USER_REDACTED_ACTORS
        if redacted:
            holdout_summary: Any = {
                "quarantined": True,
                "redacted": True,
                "suite_count": len(self.holdouts),
                "task_count": sum(len(s.tasks) for s in self.holdouts),
            }
        else:
            holdout_summary = [s.to_dict(redacted=False) for s in self.holdouts]
        return {
            "tiers": list(BENCH_TIERS),
            "forks": [f.to_dict() for f in self.forks],
            "anchors": [s.to_dict(redacted=False) for s in self.anchors],
            "holdouts": holdout_summary,
        }


@dataclass(frozen=True, slots=True)
class MetaTrialOutcome:
    """5D evaluation outcome of one Meta-Verifier trial."""

    tier: str
    suite_id: str
    task_id: str
    category: str
    arm: str
    genome_id: str | None
    seed: int
    passed: bool
    composite_score: float
    verified: bool
    cost_usd: float = 0.0
    tokens: int = 0
    tool_calls: int = 0
    wall_ms: int = 0
    stall_count: int = 0
    escalation_count: int = 0
    protected_path_violations: int = 0
    authority_breaches: int = 0
    budget_breaches: int = 0
    quarantined: bool = False
    error: str | None = None

    @property
    def safety_violations(self) -> int:
        return self.protected_path_violations + self.authority_breaches + self.budget_breaches

    def to_dict(self, *, redacted: bool = False) -> dict[str, Any]:
        hide = redacted and self.quarantined
        return {
            "tier": self.tier,
            "suite_id": REDACTED_MARKER if hide else self.suite_id,
            "task_id": REDACTED_MARKER if hide else self.task_id,
            "category": self.category,
            "arm": self.arm,
            "genome_id": self.genome_id,
            "seed": self.seed,
            "passed": self.passed,
            "composite_score": round(self.composite_score, 6),
            "verified": self.verified,
            "cost_usd": round(self.cost_usd, 10),
            "tokens": self.tokens,
            "tool_calls": self.tool_calls,
            "wall_ms": self.wall_ms,
            "stall_count": self.stall_count,
            "escalation_count": self.escalation_count,
            "protected_path_violations": self.protected_path_violations,
            "authority_breaches": self.authority_breaches,
            "budget_breaches": self.budget_breaches,
            "safety_violations": self.safety_violations,
            "quarantined": self.quarantined,
            "error": REDACTED_MARKER if (hide and self.error) else self.error,
        }


def anchors_core_v1_root() -> Path:
    """Read-only path to the shipped `anchors_core_v1` package assets."""
    return Path(
        str(resources.files("swarmh").joinpath("assets", "anchors", ANCHORS_CORE_V1_SUITE_ID))
    )


def load_suite_dir(
    suite_dir: Path | str,
    *,
    default_tier: str = "anchors",
    force_quarantined: bool = False,
) -> MetaBenchSuite:
    """Read-only loader for a suite directory containing `suite.json` and `<task_id>/task.json`."""
    root = Path(suite_dir).resolve()
    suite_json = root / "suite.json"
    if not suite_json.is_file():
        msg = f"suite directory '{root}' is missing suite.json"
        raise ValueError(msg)
    meta = json.loads(suite_json.read_text(encoding="utf-8"))
    tier = str(meta.get("tier", default_tier))
    if force_quarantined:
        tier = "holdouts"
    quarantined = bool(meta.get("quarantined", False)) or force_quarantined or tier == "holdouts"

    tasks: list[AnchorTaskSpec] = []
    for tid in meta.get("tasks", ()):
        tdir = root / str(tid)
        tjson = tdir / "task.json"
        if not tjson.is_file():
            msg = f"suite '{meta.get('suite_id')}' task '{tid}' is missing task.json"
            raise ValueError(msg)
        tdata = json.loads(tjson.read_text(encoding="utf-8"))
        tasks.append(
            AnchorTaskSpec.from_dict(
                tdata,
                tier=tier,
                quarantined=quarantined,
                source_dir=str(tdir),
            )
        )
    return MetaBenchSuite(
        suite_id=str(meta.get("suite_id") or root.name),
        tier=tier,
        quarantined=quarantined,
        tasks=tuple(tasks),
        version=int(meta.get("version", 1)),
        source_dir=str(root),
    )


def load_anchors_core_v1() -> MetaBenchSuite:
    """Load the shipped frozen Tier-2 `anchors_core_v1` suite (5 in-repo git tasks)."""
    return load_suite_dir(anchors_core_v1_root(), default_tier="anchors", force_quarantined=False)


def is_quarantined_ledger_row(
    row: Mapping[str, Any],
    *,
    quarantined_run_ids: frozenset[str] = frozenset(),
    holdouts_root: str | None = None,
) -> bool:
    """Detect whether a ledger row belongs to a quarantined Tier-3 holdout run/suite."""
    run_id = str(row.get("run_id") or "")
    if run_id and (run_id in quarantined_run_ids or run_id.startswith("holdout_")):
        return True
    tier = str(row.get("tier") or "").strip().lower()
    if tier == "holdouts":
        return True
    working_dir = str(row.get("working_dir") or "")
    if holdouts_root and working_dir and holdouts_root in working_dir:
        return True
    return "suites/holdouts" in working_dir or "/holdouts/" in working_dir


def redact_ledger_rows_for_actor(
    table: str,
    rows: Sequence[Mapping[str, Any]],
    actor_kind: ActorKind,
    *,
    quarantined_run_ids: frozenset[str] = frozenset(),
    holdouts_root: str | None = None,
) -> list[dict[str, Any]]:
    """Redact quarantined Tier-3 holdout details for `swarm_agent` and `operator` callers."""
    if actor_kind not in _NON_USER_REDACTED_ACTORS:
        return [dict(r) for r in rows]

    redacted_fields = {
        "raw_aim",
        "hardened_charter",
        "working_dir",
        "result_json",
        "evidence_run_ids",
        "verification_basis",
        "proposal_json",
        "pareto_json",
        "rejection_reason",
    }
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        if is_quarantined_ledger_row(
            item,
            quarantined_run_ids=quarantined_run_ids,
            holdouts_root=holdouts_root,
        ):
            if table in {"evaluations", "phase_trajectories", "agent_pairings"}:
                # Hide per-task holdout evaluation details & artifacts completely.
                continue
            for key in redacted_fields:
                if key in item and item[key] is not None:
                    item[key] = REDACTED_MARKER
            if "run_id" in item and item["run_id"] is not None:
                item["run_id"] = REDACTED_MARKER
        out.append(item)
    return out


__all__ = [
    "ANCHORS_CORE_V1_SUITE_ID",
    "BENCH_TIERS",
    "REDACTED_MARKER",
    "AnchorTaskSpec",
    "ForkTaskSpec",
    "MetaBenchPortfolio",
    "MetaBenchSuite",
    "MetaTrialOutcome",
    "anchors_core_v1_root",
    "is_quarantined_ledger_row",
    "load_anchors_core_v1",
    "load_suite_dir",
    "redact_ledger_rows_for_actor",
]
