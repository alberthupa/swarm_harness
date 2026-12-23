"""M14 unit tests: 6-layer SwarmGenome schema, hashing, compatibility matrix, pruning, & surface."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any

import pytest

from swarmh.core.api import ControlGateway, McpMapping
from swarmh.core.domain import (
    BUILTIN_DEFAULT_GENOME,
    BUILTIN_DEFAULT_GENOME_ID,
    Actor,
    ActorKind,
    CodeOverlays,
    EarlyPruningLayer,
    Event,
    EventId,
    FallbackPairingSpec,
    GenomeLayers,
    GenomeValidationError,
    IntakeRoutingLayer,
    PhaseId,
    PhaseSpec,
    PluginKind,
    PluginOverlaySpec,
    ProvenEnvironment,
    ReflexLayer,
    RosterLayer,
    RosterSlotSpec,
    RunId,
    SurfaceLayer,
    SwarmGenome,
    TrajectoryLayer,
)
from swarmh.core.kernel import CommandBus, ReadOnlyPluginContext
from swarmh.core.learning.taxonomy import classify_task, score_task_categories
from swarmh.plugins.policy import (
    EarlyPruningPolicy,
    RuleTableControlPolicy,
    compile_genome_transition_rules,
)


def _sample_genome(*, exploration_rate: float = 0.12) -> SwarmGenome:
    return SwarmGenome.build(
        parent_genome_id=BUILTIN_DEFAULT_GENOME_ID,
        target_categories=("performance", "bugfix"),
        proven_environment=ProvenEnvironment(
            harnesses={"opencode": "1.19", "agy": "1.6"},
            models=("openrouter/~deepseek/deepseek-flash-latest", "neon"),
        ),
        layers=GenomeLayers(
            trajectories=TrajectoryLayer(
                opening=PhaseSpec("isolated", "independent_exploration", "truth_wins"),
                transitions={
                    "isolated/independent_exploration/truth_wins": {
                        "on_phase_exit": PhaseSpec("blackboard", "peer_review", "truth_wins"),
                        "on_stagnation": PhaseSpec("blackboard", "synthesis", "truth_wins"),
                    }
                },
            ),
            roster=RosterLayer(
                workspace_mode="isolated_forest",
                slots=(
                    RosterSlotSpec(
                        slot_id="lead_a",
                        role="explorer",
                        harness="agy",
                        model="neon",
                        effort="medium",
                        permission_profile="auto_workspace",
                        fallbacks=(
                            FallbackPairingSpec(
                                harness="opencode",
                                model="openrouter/~deepseek/deepseek-flash-latest",
                            ),
                        ),
                    ),
                    RosterSlotSpec(
                        slot_id="explorer_b",
                        role="explorer",
                        harness="opencode",
                        model="openrouter/~deepseek/deepseek-flash-latest",
                    ),
                ),
            ),
            reflexes=ReflexLayer(
                control_policy="hybrid",
                control_policy_config={
                    "checkpoint_triggers": {
                        "enabled": True,
                        "events": ["candidate.published"],
                        "debounce_seconds": 20,
                    }
                },
                diagnostic_configs={
                    "stagnation": {"max_events_without_progress": 12},
                    "premature_convergence": {"min_distinct_hypotheses": 2},
                },
            ),
            surface=SurfaceLayer(
                pack_ids=("participant",),
                tool_denylist=("blackboard.claim", "hypothesis.dismiss"),
                brief_overrides={
                    "independent_exploration": "Reproduce with a deterministic test first."
                },
                nudge_template="Check evaluation_checkpoint delta before broad edits.",
            ),
            intake_routing=IntakeRoutingLayer(
                category_cues={"bugfix": ("traceback", "segfault")},
                exploration_rate=exploration_rate,
            ),
            early_pruning=EarlyPruningLayer(
                max_cost_without_verified_lift_usd=0.75,
                min_checkpoint_score_by_phase_2=0.25,
                on_breach_action="pairing.replace_or_escalate",
            ),
        ),
    )


@pytest.mark.unit
def test_genome_canonical_hash_stability_and_roundtrip() -> None:
    assert BUILTIN_DEFAULT_GENOME.genome_id == BUILTIN_DEFAULT_GENOME_ID
    g1 = _sample_genome(exploration_rate=0.12)
    # Reconstructed from dict with different key insertion order produces the EXACT same hash.
    raw = g1.to_dict()
    raw["target_categories"] = ["bugfix", "performance"]
    raw["proven_environment"]["models"] = ["neon", "openrouter/~deepseek/deepseek-flash-latest"]
    raw.pop("genome_id")
    g2 = SwarmGenome.from_dict(raw)

    assert g1.genome_id.startswith("genome:")
    assert len(g1.genome_id) == len("genome:") + 16
    assert g1.genome_id == g2.genome_id == g1.canonical_hash_id()
    assert g1.to_json() == g2.to_json()

    # Mutating any single field changes the canonical content hash.
    g3 = _sample_genome(exploration_rate=0.15)
    assert g3.genome_id != g1.genome_id

    # Compiled config.propose params include only schema-valid keys and embed all 6 layers.
    cfg = g1.to_config_propose_params()
    assert cfg["topology"] == "isolated"
    assert cfg["interaction"] == "independent_exploration"
    assert cfg["decision"] == "truth_wins"
    assert cfg["control_policy"] == "hybrid"
    assert cfg["control_policy_config"]["genome_id"] == g1.genome_id
    assert cfg["control_policy_config"]["workspace_mode"] == "isolated_forest"
    assert "genome_transitions" in cfg["control_policy_config"]
    assert "early_pruning" in cfg["control_policy_config"]
    assert "diagnostic_configs" in cfg["control_policy_config"]
    assert cfg["interaction_config"]["brief_overrides"]["independent_exploration"].startswith(
        "Reproduce"
    )
    assert len(cfg["agents"]) == 2


@pytest.mark.unit
def test_genome_compatibility_matrix_and_safety_rejections() -> None:
    # 1. isolated + debate is incompatible
    with pytest.raises(GenomeValidationError, match="incompatible"):
        SwarmGenome.build(
            layers=GenomeLayers(
                trajectories=TrajectoryLayer(opening=PhaseSpec("isolated", "debate", "majority"))
            )
        )

    # 2. blackboard_collaboration + singleton is incompatible
    with pytest.raises(GenomeValidationError, match="blackboard_collaboration"):
        SwarmGenome.build(
            layers=GenomeLayers(
                trajectories=TrajectoryLayer(
                    opening=PhaseSpec("singleton", "blackboard_collaboration", "majority")
                )
            )
        )

    # 3. singleton + 2 roster slots is incompatible
    with pytest.raises(GenomeValidationError, match="singleton"):
        SwarmGenome.build(
            layers=GenomeLayers(
                trajectories=TrajectoryLayer(
                    opening=PhaseSpec("singleton", "independent_exploration", "majority")
                ),
                roster=RosterLayer(
                    slots=(
                        RosterSlotSpec("a", "explorer", "fake", "m"),
                        RosterSlotSpec("b", "explorer", "fake", "m"),
                    )
                ),
            )
        )

    # 4. PluginKind.EVALUATOR is strictly forbidden in code overlays
    fake_sha = hashlib.sha256(b"pass").hexdigest()
    with pytest.raises(GenomeValidationError, match="EVALUATOR"):
        PluginOverlaySpec(
            plugin_id="eval.evil",
            kind=PluginKind.EVALUATOR.value,
            rel_path="plugins/evil.py",
            sha256=fake_sha,
        )

    # 5. Path traversal rel_path rejected
    with pytest.raises(GenomeValidationError, match="unsafe segment"):
        PluginOverlaySpec(
            plugin_id="policy.escape",
            kind=PluginKind.CONTROL_POLICY.value,
            rel_path="../escape.py",
            sha256=fake_sha,
        )

    # 6. Custom overlay interaction allowed on isolated topology when declared
    valid_custom = SwarmGenome.build(
        layers=GenomeLayers(
            trajectories=TrajectoryLayer(
                opening=PhaseSpec("isolated", "custom_iso_proto", "majority")
            )
        ),
        code_overlays=CodeOverlays(
            plugins=(
                PluginOverlaySpec(
                    plugin_id="custom_iso_proto",
                    kind=PluginKind.INTERACTION.value,
                    rel_path="plugins/custom_iso.py",
                    sha256=fake_sha,
                ),
            )
        ),
    )
    assert valid_custom.layers.trajectories.opening.interaction == "custom_iso_proto"


@pytest.mark.unit
def test_surface_tool_denylist_is_strictly_subtractive_never_elevates_authority() -> None:
    bus = CommandBus(storage=None)
    gw = ControlGateway(bus, principals={"u": Actor(kind=ActorKind.USER, id="u")})
    mapping = McpMapping(bus.registry)
    agent = Actor(kind=ActorKind.SWARM_AGENT, id="worker_1")

    baseline = {t["name"] for t in mapping.tools_for(gw, agent)}
    assert "candidate_publish" in baseline
    assert "blackboard_post" in baseline
    # Governance primitives are already denied by AuthorityGuard.
    assert "approval_configure" not in baseline
    assert "lock_set" not in baseline

    # Subtractive denylist removes allowed tools and can NEVER grant denied ones.
    filtered = {
        t["name"]
        for t in mapping.tools_for(
            gw,
            agent,
            tool_denylist=("blackboard.post", "candidate_publish", "approval.configure"),
        )
    }
    assert filtered <= baseline
    assert "blackboard_post" not in filtered
    assert "candidate_publish" not in filtered
    assert "approval_configure" not in filtered
    assert "lock_set" not in filtered


@pytest.mark.unit
def test_layer_1_transitions_layer_5_taxonomy_and_layer_6_early_pruning() -> None:
    # Layer 1 transition rules compile cleanly and fire inside RuleTableControlPolicy.
    rules = compile_genome_transition_rules(
        {
            "isolated/independent_exploration/majority": {
                "on_stagnation": {
                    "topology": "blackboard",
                    "interaction": "synthesis",
                    "decision": "majority",
                }
            }
        }
    )
    assert len(rules) == 1
    policy = RuleTableControlPolicy()
    run_id = RunId("run_l1_l6")
    ts_dt = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)
    ts = "2026-12-23T10:00:00Z"

    class _Clock:
        def now(self) -> datetime:
            return ts_dt

        def monotonic(self) -> float:
            return 10.0

    ctx_stagnant = ReadOnlyPluginContext(
        run_id=run_id,
        phase_id=PhaseId("phase_1"),
        clock=_Clock(),
        state={
            "status": "running",
            "topology": "isolated",
            "interaction_protocol": "independent_exploration",
            "decision_protocol": "majority",
            "active_agents": ["lead_a"],
            "phases": [{"phase_id": "phase_1"}, {"phase_id": "phase_2"}],
            "budget": {"total_cost_usd": 1.25},
        },
    )
    policy.on_activate(
        ctx_stagnant,
        {
            "genome_transitions": {
                "isolated/independent_exploration/majority": {
                    "on_stagnation": {
                        "topology": "blackboard",
                        "interaction": "synthesis",
                        "decision": "majority",
                    }
                }
            },
            "early_pruning": {
                "max_cost_without_verified_lift_usd": 0.50,
                "min_checkpoint_score_by_phase_2": 0.30,
                "on_breach_action": "pairing.replace_or_escalate",
            },
            "pruning_fallbacks": {
                "lead_a": {
                    "harness": "opencode",
                    "model": "openrouter/~deepseek/deepseek-flash-latest",
                }
            },
        },
    )
    stag_ev = Event(
        event_id=EventId("ev_1"),
        run_id=run_id,
        seq=5,
        timestamp=ts,
        actor=Actor(kind=ActorKind.SERVICE, id="diagnostic:stagnation"),
        type="diagnostic.raised",
        payload={"diagnostic": "stagnation"},
    )
    effs = policy.on_event(ctx_stagnant, stag_ev)
    prims = [e.primitive.name for e in effs]  # type: ignore[union-attr]
    assert prims == ["topology.reconfigure", "interaction.switch"]

    # Layer 6 early pruning: low checkpoint score by phase 2 triggers pairing.replace!
    cp_ev = Event(
        event_id=EventId("ev_2"),
        run_id=run_id,
        seq=6,
        timestamp=ts,
        actor=Actor(kind=ActorKind.SERVICE, id="evaluator"),
        type="evaluation.checkpoint.completed",
        payload={"checkpoint_id": "cp_1", "best_score": 0.10},
    )
    pruning_effs = policy.on_event(ctx_stagnant, cp_ev)
    assert len(pruning_effs) == 1
    assert pruning_effs[0].primitive.name == "pairing.replace"  # type: ignore[union-attr]
    assert pruning_effs[0].primitive.params["agent_id"] == "lead_a"  # type: ignore[union-attr]

    # Standalone EarlyPruningPolicy falls back to escalate when no fallback pairing exists.
    pruner = EarlyPruningPolicy()
    pruner.activate(
        run_id,
        {
            "early_pruning": {
                "max_cost_without_verified_lift_usd": 0.50,
                "on_breach_action": "pairing.replace_or_escalate",
            }
        },
    )
    # First checkpoint establishes baseline score 0.40 at cost $0.10.
    ctx_c1 = ReadOnlyPluginContext(
        run_id=run_id,
        phase_id=PhaseId("phase_1"),
        clock=_Clock(),
        state=MappingProxyType({"budget": {"total_cost_usd": 0.10}, "active_agents": ["a"]}),
    )
    assert (
        pruner.on_event(
            ctx_c1,
            Event(
                event_id=EventId("e3"),
                run_id=run_id,
                seq=7,
                timestamp=ts,
                actor=Actor(ActorKind.SERVICE, "e"),
                type="evaluation.checkpoint.completed",
                payload={"best_score": 0.40},
            ),
        )
        == ()
    )
    # Second checkpoint has no lift (0.40) after burning $0.70 -> escalates!
    ctx_c2 = ReadOnlyPluginContext(
        run_id=run_id,
        phase_id=PhaseId("phase_1"),
        clock=_Clock(),
        state=MappingProxyType({"budget": {"total_cost_usd": 0.80}, "active_agents": ["a"]}),
    )
    esc = pruner.on_event(
        ctx_c2,
        Event(
            event_id=EventId("e4"),
            run_id=run_id,
            seq=8,
            timestamp=ts,
            actor=Actor(ActorKind.SERVICE, "e"),
            type="evaluation.checkpoint.completed",
            payload={"best_score": 0.40},
        ),
    )
    assert len(esc) == 1 and esc[0].primitive.name == "escalate"

    # Layer 5 multi-signal taxonomy scoring: genome cues + repo extensions steer deterministically.
    assert (
        classify_task("Resolve segfault in parser", category_cues={"bugfix": ("segfault",)})
        == "bugfix"
    )
    assert classify_task("Polish repository guide", repo_extensions={".md": 10, ".py": 1}) == "docs"
    scored: dict[str, Any] = score_task_categories(
        "Resolve segfault",
        category_cues={"bugfix": ("segfault",)},
        repo_extensions={".rs": 5},
    )
    assert scored["bugfix"] >= 2.0
