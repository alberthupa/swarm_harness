"""Meta-Swarm RSI Proposer ("Step 2", M17, ADR 0026).

Architectural separation of powers (`Producer != Evaluator`):
- `MetaSwarmProposer` ONLY analyzes failure clusters & negative memory, drives a bounded
  Swarm Harness proposer meta-run (`metadata.run_kind="rsi_proposer"`, `metadata.rsi=false`,
  `decision="truth_wins"`), verifies candidate `SwarmGenome` schema/compatibility/AST+sandbox
  purity/hash deduplication, and registers surviving candidates strictly at `stage="hypothesis"`.
- This module NEVER advances genomes to `fork_anchor_verified`, `canary`, or `promoted_default`;
  only the independent `MetaVerifier` (`core/daemon/meta_verifier.py`) may write post-hypothesis
  stage transitions (enforced by `tests/arch/test_meta_producer_not_evaluator.py`).
"""

from __future__ import annotations

import json
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from swarmh.adapters.evaluator_deterministic import DeterministicVerifierAdapter, SubprocessRunner
from swarmh.adapters.genome_store import FileGenomeStoreAdapter, write_candidate_genome_files
from swarmh.adapters.harness_agy import AgyHarnessDriver
from swarmh.adapters.harness_claude import ClaudeHarnessDriver
from swarmh.adapters.harness_codex import CodexHarnessDriver
from swarmh.adapters.harness_fake import FakeHarnessDriver
from swarmh.adapters.harness_opencode import OpenCodeHarnessDriver
from swarmh.adapters.harness_pi import PiHarnessDriver
from swarmh.adapters.session_fake import FakeSessionAdapter
from swarmh.adapters.session_hc import HcSessionAdapter
from swarmh.adapters.storage_memory import InMemoryStorageAdapter
from swarmh.adapters.workspace_git import GitWorkspaceAdapter, materialize_anchor_repo
from swarmh.core.daemon.runtime import SwarmDaemon
from swarmh.core.domain import (
    BUILTIN_DEFAULT_GENOME,
    Actor,
    ActorKind,
    CommandReply,
    CommandStatus,
    Envelope,
    GenomeStorePort,
    HarnessDriverPort,
    LedgerPort,
    PrimitiveMode,
    ProposalRow,
    RunId,
    SessionPort,
    SwarmGenome,
)
from swarmh.core.kernel import internal_command_ids
from swarmh.core.learning import (
    DEFAULT_TASK_CATEGORY,
    GenomeLifecycleManager,
    aggregate_failure_clusters,
    build_rsi_memory_lookup,
    dry_run_validate_genome,
    normalize_category,
)

PROPOSER_USER = Actor(kind=ActorKind.USER, id="rsi_proposer_runner")

_PROPOSER_VERIFIER_PROFILE: dict[str, Any] = {
    "id": "rsi_proposer_genome_check_v1",
    "version": 1,
    "artifact_checks": [
        {
            "id": "genome_manifest_exists",
            "kind": "file.exists",
            "path": "genome.json",
        },
        {
            "id": "genome_manifest_valid_json",
            "kind": "json.valid",
            "path": "genome.json",
        },
        {
            "id": "genome_manifest_schema_version",
            "kind": "json.has_key",
            "path": "genome.json",
            "key": "schema_version",
        },
        {
            "id": "genome_manifest_layers",
            "kind": "json.has_key",
            "path": "genome.json",
            "key": "layers",
        },
    ],
}

# Candidate mutation library used by deterministic `session="fake"` proposer runs.
# Each entry targets common failure clusters (stalls, cost waste, peer critique gaps, isolation).
_FAKE_MUTATION_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "tag": "isolated_critique_early_prune",
        "rationale": "Isolate agent worktrees + peer_review + early cost pruning for stalled runs",
        "opening": {
            "topology": "mesh",
            "interaction": "peer_review",
            "decision": "truth_wins",
        },
        "workspace_mode": "isolated_forest",
        "stagnation_rounds": 2,
        "max_cost_without_lift": 0.60,
        "min_phase2_score": 0.25,
    },
    {
        "tag": "star_synthesis_tight_budget",
        "rationale": (
            "Hub-and-spoke synthesis with tighter checkpoint pruning to cut tool/token cost"
        ),
        "opening": {
            "topology": "star",
            "interaction": "synthesis",
            "decision": "truth_wins",
        },
        "workspace_mode": "isolated_forest",
        "stagnation_rounds": 2,
        "max_cost_without_lift": 0.45,
        "min_phase2_score": 0.30,
    },
    {
        "tag": "blackboard_collab_resilient",
        "rationale": "Shared blackboard collaboration with premature-convergence escape",
        "opening": {
            "topology": "mesh",
            "interaction": "blackboard_collaboration",
            "decision": "truth_wins",
        },
        "workspace_mode": "shared",
        "stagnation_rounds": 3,
        "max_cost_without_lift": 0.55,
        "min_phase2_score": 0.20,
    },
    {
        "tag": "debate_isolated_guarded",
        "rationale": "Structured debate on isolated trees with strict stagnation recovery",
        "opening": {
            "topology": "mesh",
            "interaction": "debate",
            "decision": "truth_wins",
        },
        "workspace_mode": "isolated_forest",
        "stagnation_rounds": 1,
        "max_cost_without_lift": 0.50,
        "min_phase2_score": 0.35,
    },
    {
        "tag": "independent_fast_prune",
        "rationale": "Low-overhead independent exploration with aggressive early pruning",
        "opening": {
            "topology": "isolated",
            "interaction": "independent_exploration",
            "decision": "truth_wins",
        },
        "workspace_mode": "isolated_forest",
        "stagnation_rounds": 2,
        "max_cost_without_lift": 0.35,
        "min_phase2_score": 0.25,
    },
)


@dataclass(frozen=True, slots=True)
class CandidateDraft:
    """One candidate genome draft (and optional pure Python overlays) submitted to the proposer."""

    genome_payload: Mapping[str, Any]
    overlay_sources: Mapping[str, str] = field(default_factory=dict)
    rationale: str = ""


@dataclass(frozen=True, slots=True)
class ProposalOutcome:
    proposal_id: str
    genome_id: str | None
    status: str
    rationale: str
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "genome_id": self.genome_id,
            "status": self.status,
            "rationale": self.rationale,
            "errors": list(self.errors),
        }


@dataclass(frozen=True, slots=True)
class ProposeReport:
    run_id: str
    task_category: str
    session: str
    registered_genome_ids: tuple[str, ...]
    outcomes: tuple[ProposalOutcome, ...]
    failure_clusters_seen: int
    negative_memory_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "task_category": self.task_category,
            "session": self.session,
            "registered_genome_ids": list(self.registered_genome_ids),
            "outcomes": [o.to_dict() for o in self.outcomes],
            "failure_clusters_seen": self.failure_clusters_seen,
            "negative_memory_count": self.negative_memory_count,
        }


def _default_now_ms() -> int:
    return int(time.time() * 1000)


def _build_drivers(session: str) -> dict[str, HarnessDriverPort]:
    if session != "hc":
        return {"fake": FakeHarnessDriver("fake")}
    return {
        "agy": AgyHarnessDriver(),
        "claude": ClaudeHarnessDriver(),
        "codex": CodexHarnessDriver(),
        "opencode": OpenCodeHarnessDriver(),
        "pi": PiHarnessDriver(),
    }


def _synthesize_fake_drafts(
    *,
    base_genome: SwarmGenome,
    task_category: str,
    known_genome_ids: AbstractSet[str],
    failure_clusters: Sequence[Mapping[str, Any]],
    count: int,
    harness: str,
    model: str,
) -> list[CandidateDraft]:
    """Generate `count` novel, failure-informed 6-layer genome mutations avoiding known hashes."""
    drafts: list[CandidateDraft] = []
    seen_ids = set(known_genome_ids)
    cluster_hint = (
        str(failure_clusters[0].get("diagnostic_kind", "general"))
        if failure_clusters
        else "baseline"
    )
    base_dict = base_genome.to_dict()

    for idx, tmpl in enumerate(_FAKE_MUTATION_TEMPLATES):
        if len(drafts) >= count:
            break
        for nudge_variant in range(4):
            cand = json.loads(json.dumps(base_dict))
            cand.pop("genome_id", None)
            cand["parent_genome_id"] = base_genome.genome_id
            layers = cand["layers"]
            layers["1_trajectories"]["opening"] = dict(tmpl["opening"])
            layers["2_roster"]["workspace_mode"] = str(tmpl["workspace_mode"])
            layers["3_reflexes"]["diagnostic_configs"] = {
                "stagnation": {
                    "enabled": True,
                    "rounds_without_progress": int(tmpl["stagnation_rounds"]),
                }
            }
            layers["4_surface"]["nudge_template"] = (
                f"Focus on {task_category} ({cluster_hint}; variant {tmpl['tag']}_{nudge_variant})"
            )
            layers["6_early_pruning"] = {
                "max_cost_without_verified_lift_usd": round(
                    float(tmpl["max_cost_without_lift"]) + 0.01 * nudge_variant, 4
                ),
                "min_checkpoint_score_by_phase_2": float(tmpl["min_phase2_score"]),
                "on_breach_action": "pairing.replace",
            }
            cand["proven_environment"] = {
                "harnesses": {harness: "fake-1.0.0" if harness == "fake" else "1.0"},
                "models": [model],
            }
            genome = SwarmGenome.from_dict(cand)
            if genome.genome_id in seen_ids:
                continue
            seen_ids.add(genome.genome_id)
            drafts.append(
                CandidateDraft(
                    genome_payload=genome.to_dict(),
                    overlay_sources={},
                    rationale=f"{tmpl['rationale']} (cluster={cluster_hint}, idx={idx})",
                )
            )
            break
    return drafts


def _read_candidate_from_tree(tree_path: Path) -> tuple[dict[str, Any] | None, dict[str, str], str]:
    manifest = tree_path / "genome.json"
    if not manifest.is_file():
        return None, {}, "hc proposer did not produce genome.json in candidate worktree"
    try:
        parsed = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, {}, f"invalid genome.json: {exc}"
    if not isinstance(parsed, Mapping):
        return None, {}, "genome.json root must be a JSON object"
    overlays: dict[str, str] = {}
    code_overlays = parsed.get("code_overlays")
    if isinstance(code_overlays, Mapping):
        for entry in code_overlays.get("plugins") or ():
            if isinstance(entry, Mapping) and entry.get("rel_path"):
                rel = str(entry["rel_path"])
                p = (tree_path / rel).resolve()
                try:
                    p.relative_to(tree_path.resolve())
                except ValueError:
                    return None, {}, f"overlay path escapes worktree: {rel}"
                if p.is_file():
                    overlays[rel] = p.read_text(encoding="utf-8")
    return dict(parsed), overlays, ""


class MetaSwarmProposer:
    """Runs bounded Swarm Harness meta-runs that ONLY propose & register hypotheses."""

    def __init__(
        self,
        ledger: LedgerPort,
        genome_store: GenomeStorePort,
        *,
        now_ms: Callable[[], int] | None = None,
    ) -> None:
        self._ledger = ledger
        self._genome_store = genome_store
        self._lifecycle = GenomeLifecycleManager(ledger, now_ms=now_ms)
        self._now_ms = now_ms if now_ms is not None else _default_now_ms

    def propose(
        self,
        *,
        task_category: str | None = None,
        session: str = "fake",
        count: int = 3,
        harness: str = "agy",
        model: str = "neon",
        effort: str | None = "medium",
        max_wall_seconds: float = 120.0,
        max_cost_usd: float = 1.0,
        hc_binary: str = "hc",
        quarantined_run_ids: AbstractSet[str] = frozenset(),
        candidate_drafts: Sequence[CandidateDraft] | None = None,
        environment_fingerprint: str | None = None,
    ) -> ProposeReport:
        """Execute one bounded proposer meta-run and register passing candidates as `hypothesis`."""
        category = (
            normalize_category(task_category) if task_category else DEFAULT_TASK_CATEGORY
        ) or DEFAULT_TASK_CATEGORY
        clusters = aggregate_failure_clusters(
            self._ledger,
            task_category=category,
            quarantined_run_ids=quarantined_run_ids,
        )
        memory = build_rsi_memory_lookup(
            self._ledger,
            task_category=category,
            actor_kind=ActorKind.SWARM_AGENT,
            quarantined_run_ids=quarantined_run_ids,
        )
        known_ids = frozenset(str(gid) for gid in memory.get("known_genome_ids", ()))
        neg_count = len(memory.get("negative_memory", {}).get("rejected_verdicts", ()))

        routing = self._lifecycle.active_routing(category)
        base_genome = BUILTIN_DEFAULT_GENOME
        if routing.promoted_default is not None:
            loaded = self._genome_store.get(routing.promoted_default.genome_id)
            if loaded is not None:
                base_genome = loaded

        run_id_str = f"rsi_propose_{category}_{uuid.uuid4().hex[:8]}"
        run_id = RunId(run_id_str)
        registered: list[str] = []
        outcomes: list[ProposalOutcome] = []

        with tempfile.TemporaryDirectory(prefix="swarmh-rsi-proposer-") as tmp_root:
            root = Path(tmp_root)
            seed_template = root / "seed_template"
            write_candidate_genome_files(seed_template, BUILTIN_DEFAULT_GENOME.to_dict())
            seed_repo = root / "seed_repo"
            materialize_anchor_repo(seed_template, seed_repo)

            workspace = GitWorkspaceAdapter(root / "workspaces")
            verifier = DeterministicVerifierAdapter(
                evaluator_id="eval:deterministic",
                runner=SubprocessRunner(),
                snapshot_reader=workspace,
                default_profile=_PROPOSER_VERIFIER_PROFILE,
            )
            session_port: SessionPort = (
                HcSessionAdapter(hc_binary=hc_binary) if session == "hc" else FakeSessionAdapter()
            )
            daemon = SwarmDaemon(
                storage=InMemoryStorageAdapter(),
                session_port=session_port,
                drivers=_build_drivers(session),
                evaluators={"eval:deterministic": verifier},
                default_evaluator_id="eval:deterministic",
                workspace=workspace,
                monitor_staleness=False,
                async_evaluations=False,
                # Prevent in-process proposer agents from auto-spawning orphan swarmhd in /tmp.
                spawn_env_provider=lambda _rid, _aid: {"SWARMH_NO_AUTOSTART": "1"},
            )
            cmd_n = 0

            def _send(
                primitive: str,
                params: Mapping[str, Any],
                *,
                actor: Actor = PROPOSER_USER,
            ) -> CommandReply:
                nonlocal cmd_n
                cmd_n += 1
                env_id, cmd_id = internal_command_ids(daemon.bus, run_id, "propose", cmd_n)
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
                        "aim": f"Propose novel 6-layer SwarmGenome candidates for {category}",
                        "approval_mode": "autonomous",
                        "working_dir": str(seed_repo),
                        "metadata": {
                            "run_kind": "rsi_proposer",
                            "rsi": False,
                            "task_category": category,
                            "max_cost_usd": max_cost_usd,
                        },
                    },
                )
                _send("workspace.init", {"source": str(seed_repo)})
                hc_tree_path: Path | None = None
                if session == "hc" and candidate_drafts is None:
                    _send(
                        "tree.create",
                        {
                            "name": "proposer_tree_0",
                            "base_ref": "base",
                            "owner_agent_id": "proposer_1",
                        },
                    )
                    trec0 = (
                        daemon.bus.state_store.projections(run_id).workspace.trees.get(
                            "proposer_tree_0"
                        )
                        or {}
                    )
                    hc_tree_path = Path(str(trec0.get("path") or ""))
                _send(
                    "objective.propose",
                    {
                        "statement": (
                            f"Diagnose failure clusters for {category} and propose novel "
                            "validated 6-layer SwarmGenome candidates."
                        )
                    },
                )
                agent_harness = harness if session == "hc" else "fake"
                agent_model = model if session == "hc" else "fake-model-default"
                agent_opts: dict[str, Any] = {
                    "permission_profile": "full_access" if session == "hc" else "auto_workspace",
                }
                if hc_tree_path is not None and hc_tree_path.is_dir():
                    agent_opts["cwd"] = str(hc_tree_path)
                agent_entry: dict[str, Any] = {
                    "agent_id": "proposer_1",
                    "role": "proposer",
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
                                "profile": dict(_PROPOSER_VERIFIER_PROFILE),
                            }
                        ],
                        "control_policy_config": {
                            "surface_config": {"pack_ids": ["participant", "rsi_proposer"]}
                        },
                    },
                )

                # Determine candidate drafts to evaluate through the meta-run.
                drafts: list[CandidateDraft] = []
                if candidate_drafts is not None:
                    drafts = list(candidate_drafts)
                elif session == "fake":
                    drafts = _synthesize_fake_drafts(
                        base_genome=base_genome,
                        task_category=category,
                        known_genome_ids=known_ids,
                        failure_clusters=clusters,
                        count=max(1, int(count)),
                        harness=harness,
                        model=model,
                    )
                else:
                    # Real `hc` proposer session: wait for readiness in isolated worktree, prompt.
                    tpath = hc_tree_path if hc_tree_path is not None else seed_repo
                    t_start = time.monotonic()
                    ready_deadline = min(t_start + max_wall_seconds, t_start + 30.0)
                    while time.monotonic() < ready_deadline:
                        sid = daemon.agent_manager.session_id_for(run_id, "proposer_1")
                        if sid is None:
                            break
                        st = session_port.status(sid)
                        if st.state.is_ready_for_turn_send() or st.state.is_terminal():
                            break
                        time.sleep(0.25)
                    prompt = (
                        f"You are an RSI Meta-Swarm Proposer for category '{category}'.\n"
                        f"Work strictly inside {tpath} and write a valid 6-layer SwarmGenome "
                        "manifest to `genome.json`.\n"
                        "Do NOT run the `swarmh` CLI (the harness commits and evaluates your "
                        "worktree automatically in-process).\n"
                        "IMPORTANT: You MUST change `genome_id` to a new unique ID (e.g. "
                        f"`genome:mut_{uuid.uuid4().hex[:8]}`), set `parent_genome_id` to "
                        f"`{base_genome.genome_id}`, and modify at least one layer to address "
                        "the failure clusters before ending your turn.\n"
                        f"Known genome IDs to NOT repeat: {sorted(known_ids)[:15]}\n"
                        f"Failure clusters summary: {json.dumps(clusters[:3])}\n"
                        f"Baseline genome template:\n{base_genome.to_json()}\n"
                    )
                    _send("agent.send", {"agent_id": "proposer_1", "text": prompt})
                    deadline = t_start + max_wall_seconds
                    while time.monotonic() < deadline:
                        sid = daemon.agent_manager.session_id_for(run_id, "proposer_1")
                        if sid is None:
                            break
                        st = session_port.status(sid)
                        if st.state.is_terminal() or (
                            st.turn > 0 and st.state.is_ready_for_turn_send()
                        ):
                            break
                        time.sleep(0.5)
                    _send("tree.commit", {"tree_id": "proposer_tree_0", "message": "hc proposal"})
                    parsed_hc, overlays_hc, err_hc = _read_candidate_from_tree(tpath)
                    if (
                        parsed_hc is not None
                        and str(parsed_hc.get("genome_id") or "") == base_genome.genome_id
                    ):
                        err_hc = (
                            f"Proposer left genome_id unchanged ('{base_genome.genome_id}'); "
                            "must emit a novel mutated genome"
                        )
                        parsed_hc = None
                    if parsed_hc is None:
                        pid = f"prop_{uuid.uuid4().hex[:10]}"
                        self._ledger.record_proposal(
                            ProposalRow(
                                proposal_id=pid,
                                proposer_run_id=run_id_str,
                                genome_id="invalid",
                                parent_genome_id=base_genome.genome_id,
                                task_category=category,
                                rationale=err_hc,
                                status="rejected_validation",
                                created_at_ms=self._now_ms(),
                            )
                        )
                        outcomes.append(
                            ProposalOutcome(
                                proposal_id=pid,
                                genome_id=None,
                                status="rejected_validation",
                                rationale=err_hc,
                                errors=(err_hc,),
                            )
                        )
                    else:
                        drafts = [
                            CandidateDraft(
                                genome_payload=parsed_hc,
                                overlay_sources=overlays_hc,
                                rationale="hc meta-swarm proposer candidate",
                            )
                        ]

                proposer_actor = Actor(kind=ActorKind.SWARM_AGENT, id="proposer_1")
                accepted_cand_ids: list[str] = []

                for idx, draft in enumerate(drafts):
                    pid = f"prop_{uuid.uuid4().hex[:10]}"
                    tree_name = f"cand_genome_{idx}"
                    _send(
                        "tree.create",
                        {"name": tree_name, "base_ref": "base", "owner_agent_id": "proposer_1"},
                    )
                    proj = daemon.bus.state_store.projections(run_id)
                    tree_path = Path(str((proj.workspace.trees.get(tree_name) or {}).get("path")))
                    write_candidate_genome_files(
                        tree_path,
                        draft.genome_payload,
                        draft.overlay_sources,
                    )
                    _send("tree.commit", {"tree_id": tree_name, "message": f"candidate {idx}"})
                    commit_sha = str(
                        (
                            daemon.bus.state_store.projections(run_id).workspace.trees.get(
                                tree_name
                            )
                            or {}
                        ).get("head")
                        or ""
                    )
                    cand_id = f"cand_genome_{idx}"
                    _send(
                        "candidate.publish",
                        {
                            "candidate_id": cand_id,
                            "summary": draft.rationale or f"candidate genome {idx}",
                            "tree_id": tree_name,
                            "tree_commit": commit_sha,
                        },
                        actor=proposer_actor,
                    )
                    _send(
                        "evaluation.request",
                        {
                            "category": "artifact",
                            "evaluator_id": "eval:deterministic",
                            "candidate_ids": [cand_id],
                        },
                    )
                    eval_proj = daemon.bus.state_store.projections(run_id).evaluation
                    latest_eval = eval_proj.results.get(eval_proj.latest_eval_id or "", {})
                    art_block = latest_eval.get("artifact")
                    constraints_map = (
                        art_block.get("constraints_satisfied")
                        if isinstance(art_block, Mapping)
                        else {}
                    )
                    eval_passed = isinstance(constraints_map, Mapping) and bool(
                        constraints_map.get(cand_id, False)
                    )

                    validation = dry_run_validate_genome(
                        self._ledger,
                        genome_payload=draft.genome_payload,
                        overlay_sources=draft.overlay_sources,
                    )
                    gid = validation.get("genome_id")

                    if not eval_passed:
                        err = "eval:deterministic failed on candidate genome manifest"
                        self._ledger.record_proposal(
                            ProposalRow(
                                proposal_id=pid,
                                proposer_run_id=run_id_str,
                                genome_id=str(gid or "invalid"),
                                parent_genome_id=base_genome.genome_id,
                                task_category=category,
                                rationale=draft.rationale or err,
                                status="rejected_eval",
                                created_at_ms=self._now_ms(),
                            )
                        )
                        outcomes.append(
                            ProposalOutcome(pid, gid, "rejected_eval", draft.rationale, (err,))
                        )
                        continue

                    if validation.get("duplicate"):
                        errs = tuple(str(e) for e in validation.get("errors", ()))
                        self._ledger.record_proposal(
                            ProposalRow(
                                proposal_id=pid,
                                proposer_run_id=run_id_str,
                                genome_id=str(gid or "duplicate"),
                                parent_genome_id=base_genome.genome_id,
                                task_category=category,
                                rationale=draft.rationale or "duplicate genome hash vetoed",
                                status="rejected_duplicate",
                                created_at_ms=self._now_ms(),
                            )
                        )
                        outcomes.append(
                            ProposalOutcome(pid, gid, "rejected_duplicate", draft.rationale, errs)
                        )
                        continue

                    if not validation.get("valid"):
                        errs = tuple(str(e) for e in validation.get("errors", ()))
                        self._ledger.record_proposal(
                            ProposalRow(
                                proposal_id=pid,
                                proposer_run_id=run_id_str,
                                genome_id=str(gid or "invalid"),
                                parent_genome_id=base_genome.genome_id,
                                task_category=category,
                                rationale=draft.rationale or "; ".join(errs),
                                status="rejected_validation",
                                created_at_ms=self._now_ms(),
                            )
                        )
                        outcomes.append(
                            ProposalOutcome(pid, gid, "rejected_validation", draft.rationale, errs)
                        )
                        continue

                    genome = SwarmGenome.from_dict(draft.genome_payload)
                    overlay_bytes = {
                        rel: src.encode("utf-8") for rel, src in draft.overlay_sources.items()
                    }
                    cert = self._genome_store.save(genome, overlay_files=overlay_bytes)
                    if not cert.certified:
                        err_msg = cert.error or "sandbox certification failed"
                        self._ledger.record_proposal(
                            ProposalRow(
                                proposal_id=pid,
                                proposer_run_id=run_id_str,
                                genome_id=genome.genome_id,
                                parent_genome_id=genome.parent_genome_id,
                                task_category=category,
                                rationale=draft.rationale or err_msg,
                                status="rejected_sandbox",
                                created_at_ms=self._now_ms(),
                            )
                        )
                        outcomes.append(
                            ProposalOutcome(
                                pid,
                                genome.genome_id,
                                "rejected_sandbox",
                                draft.rationale,
                                (err_msg,),
                            )
                        )
                        continue

                    # Register strictly at `stage="hypothesis"` — NEVER advance stages here!
                    self._lifecycle.register_hypothesis(
                        genome,
                        task_category=category,
                        environment_fingerprint=environment_fingerprint,
                    )
                    self._ledger.record_proposal(
                        ProposalRow(
                            proposal_id=pid,
                            proposer_run_id=run_id_str,
                            genome_id=genome.genome_id,
                            parent_genome_id=genome.parent_genome_id or base_genome.genome_id,
                            task_category=category,
                            rationale=draft.rationale or "registered hypothesis",
                            status="registered_hypothesis",
                            created_at_ms=self._now_ms(),
                        )
                    )
                    registered.append(genome.genome_id)
                    accepted_cand_ids.append(cand_id)
                    outcomes.append(
                        ProposalOutcome(
                            pid,
                            genome.genome_id,
                            "registered_hypothesis",
                            draft.rationale,
                        )
                    )

                _send("decision.request", {"reason": "proposer_candidates_evaluated"})
                term_params: dict[str, Any] = {
                    "outcome": "accepted" if accepted_cand_ids else "aborted",
                    "reason": "rsi proposer meta-run complete",
                }
                if accepted_cand_ids:
                    term_params["selected_candidate_id"] = accepted_cand_ids[0]
                reply = _send("run.terminate", term_params)
                if (
                    reply.status is not CommandStatus.ACCEPTED
                    and "selected_candidate_id" in term_params
                ):
                    _send(
                        "run.terminate",
                        {"outcome": "aborted", "reason": "rsi proposer meta-run complete"},
                    )
            finally:
                daemon.close()
                close_fn = getattr(session_port, "close", None)
                if callable(close_fn):
                    close_fn()

        return ProposeReport(
            run_id=run_id_str,
            task_category=category,
            session=session,
            registered_genome_ids=tuple(registered),
            outcomes=tuple(outcomes),
            failure_clusters_seen=len(clusters),
            negative_memory_count=neg_count,
        )


def make_default_genome_store(learning_home: Path | str) -> FileGenomeStoreAdapter:
    return FileGenomeStoreAdapter(Path(learning_home).resolve() / "genomes")


__all__ = [
    "CandidateDraft",
    "MetaSwarmProposer",
    "ProposalOutcome",
    "ProposeReport",
    "make_default_genome_store",
]
