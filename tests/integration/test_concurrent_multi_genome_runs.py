"""M14 integration test: two concurrent multi-genome runs in one LocalSwarmd with replay proof."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest

from swarmh.core.daemon.serve import LocalSwarmd
from swarmh.core.domain import (
    Actor,
    ActorKind,
    CodeOverlays,
    GenomeLayers,
    PhaseSpec,
    PluginKind,
    PluginOverlaySpec,
    ReflexLayer,
    RosterLayer,
    RosterSlotSpec,
    RunId,
    SurfaceLayer,
    SwarmGenome,
    TrajectoryLayer,
)
from swarmh.core.kernel.replay import ReplayScrubber
from swarmh.sdk import SwarmClient


def _make_policy_source(plugin_id: str, target_interaction: str) -> bytes:
    src = f'''
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from swarmh.core.domain import (
    Done,
    Effects,
    Event,
    PluginContext,
    PluginKind,
    Primitive,
    ProposedPrimitive,
)


class CustomPolicy:
    @property
    def id(self) -> str:
        return "{plugin_id}"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def kind(self) -> PluginKind:
        return PluginKind.CONTROL_POLICY

    @property
    def config_schema(self) -> Mapping[str, Any]:
        return {{"type": "object", "properties": {{}}}}

    def on_activate(self, ctx: PluginContext, config: Mapping[str, Any]) -> Effects:
        return ()

    def on_event(self, ctx: PluginContext, event: Event) -> Effects:
        if event.type == "diagnostic.raised" and event.payload.get("diagnostic") == "stagnation":
            return (
                ProposedPrimitive(
                    primitive=Primitive(
                        name="interaction.switch",
                        params={{"protocol": "{target_interaction}"}},
                    ),
                    justification="custom Option-B policy switch on stagnation",
                ),
            )
        return ()

    def on_deactivate(self, ctx: PluginContext) -> Effects:
        return (Done(result={{"policy": self.id}}),)
'''
    return src.encode("utf-8")


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "README.md").write_text("# demo\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, check=True)


@pytest.mark.integration
def test_concurrent_multi_genome_runs_isolated_with_exact_replay(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    alpha_src = _make_policy_source("policy.genome_alpha", "synthesis")
    beta_src = _make_policy_source("policy.genome_beta", "peer_review")

    genome_alpha = SwarmGenome.build(
        target_categories=("bugfix",),
        layers=GenomeLayers(
            trajectories=TrajectoryLayer(
                opening=PhaseSpec("blackboard", "independent_exploration", "majority")
            ),
            roster=RosterLayer(
                workspace_mode="isolated_forest",
                slots=(
                    RosterSlotSpec("a1", "explorer", "fake", "fake-model-default"),
                    RosterSlotSpec("a2", "explorer", "fake", "fake-model-default"),
                ),
            ),
            reflexes=ReflexLayer(
                control_policy="policy.genome_alpha",
                diagnostic_configs={
                    # Tight stagnation threshold for run_alpha: triggers on 2 repeated publishes!
                    "stagnation": {"repeat_limit": 2},
                },
            ),
            surface=SurfaceLayer(
                pack_ids=("participant",),
                tool_denylist=("blackboard.claim",),
                brief_overrides={"independent_exploration": "ALPHA_BRIEF_OVERRIDE"},
                nudge_template="ALPHA_NUDGE",
            ),
        ),
        code_overlays=CodeOverlays(
            plugins=(
                PluginOverlaySpec(
                    plugin_id="policy.genome_alpha",
                    kind=PluginKind.CONTROL_POLICY.value,
                    rel_path="plugins/alpha_policy.py",
                    sha256=hashlib.sha256(alpha_src).hexdigest(),
                ),
            )
        ),
    )

    genome_beta = SwarmGenome.build(
        target_categories=("feature",),
        layers=GenomeLayers(
            trajectories=TrajectoryLayer(
                opening=PhaseSpec("blackboard", "independent_exploration", "majority")
            ),
            roster=RosterLayer(
                workspace_mode="shared",
                slots=(RosterSlotSpec("b1", "explorer", "fake", "fake-model-default"),),
            ),
            reflexes=ReflexLayer(
                control_policy="policy.genome_beta",
                diagnostic_configs={
                    # Loose stagnation threshold for run_beta: does NOT fire after 2 publishes!
                    "stagnation": {"repeat_limit": 10},
                },
            ),
            surface=SurfaceLayer(
                pack_ids=("participant",),
                tool_denylist=("hypothesis.dismiss",),
                brief_overrides={"independent_exploration": "BETA_BRIEF_OVERRIDE"},
                nudge_template="BETA_NUDGE",
            ),
        ),
        code_overlays=CodeOverlays(
            plugins=(
                PluginOverlaySpec(
                    plugin_id="policy.genome_beta",
                    kind=PluginKind.CONTROL_POLICY.value,
                    rel_path="plugins/beta_policy.py",
                    sha256=hashlib.sha256(beta_src).hexdigest(),
                ),
            )
        ),
    )

    tok_a1 = "tok-a1"
    tok_b1 = "tok-b1"
    srv = LocalSwarmd(
        tmp_path / "state",
        session="fake",
        extra_principals={
            tok_a1: Actor(kind=ActorKind.SWARM_AGENT, id="a1"),
            tok_b1: Actor(kind=ActorKind.SWARM_AGENT, id="b1"),
        },
    ).start()
    try:
        # Certify & register both Option-B genomes in the daemon's FileGenomeStoreAdapter.
        rep_a = srv.genome_store.save(
            genome_alpha, overlay_files={"plugins/alpha_policy.py": alpha_src}
        )
        rep_b = srv.genome_store.save(
            genome_beta, overlay_files={"plugins/beta_policy.py": beta_src}
        )
        assert rep_a.certified is True, rep_a
        assert rep_b.certified is True, rep_b
        srv.daemon.load_genome_plugins(genome_alpha.genome_id)
        srv.daemon.load_genome_plugins(genome_beta.genome_id)

        user_token = (srv.paths.tokens / "user.token").read_text(encoding="utf-8").strip()
        with SwarmClient.connect_unix(str(srv.paths.socket), token=user_token) as user:
            # Launch BOTH runs concurrently in autonomous mode with their distinct genomes.
            for rid, genome in (("run_alpha", genome_alpha), ("run_beta", genome_beta)):
                user.submit(
                    rid,
                    "run.create",
                    {
                        "aim": f"Concurrent genome run {rid}",
                        "approval_mode": "autonomous",
                        "working_dir": str(repo),
                    },
                )
                user.submit(rid, "objective.propose", {"statement": f"Goal for {rid}"})
                res = user.submit(rid, "config.propose", genome.to_config_propose_params())
                assert res["status"] == "accepted", res

            # 1. Layer 2 workspace_mode isolation: run_alpha auto-initialized git forest +
            #    isolated agent worktrees, while run_beta remained shared with zero trees.
            snap_a = user.snapshot("run_alpha")["projections"]
            snap_b = user.snapshot("run_beta")["projections"]
            assert snap_a["workspace"]["base_sha"] is not None
            assert set(snap_a["workspace"]["views"]) >= {"a1", "a2"}
            assert snap_b["workspace"]["base_sha"] is None

            # 2. Layer 4 brief_overrides + nudge_template are isolated per run.
            brief_a = user.call("agent.brief", {"run_id": "run_alpha", "agent_id": "a1"})
            brief_b = user.call("agent.brief", {"run_id": "run_beta", "agent_id": "b1"})
            assert "ALPHA_BRIEF_OVERRIDE" in brief_a["text"]
            assert "BETA_BRIEF_OVERRIDE" not in brief_a["text"]
            assert brief_a["nudge_template"] == "ALPHA_NUDGE"
            assert "BETA_BRIEF_OVERRIDE" in brief_b["text"]
            assert "ALPHA_BRIEF_OVERRIDE" not in brief_b["text"]
            assert brief_b["nudge_template"] == "BETA_NUDGE"

        # 3. Layer 4 subtractive tool_denylist isolated per run via MCP tools/list.
        with SwarmClient.connect_unix(str(srv.paths.socket), token=tok_a1) as ca:
            tools_a = {t["name"] for t in ca.call("tools/list", {"run_id": "run_alpha"})["tools"]}
            assert "blackboard_claim" not in tools_a
            assert "hypothesis_dismiss" in tools_a
        with SwarmClient.connect_unix(str(srv.paths.socket), token=tok_b1) as cb:
            tools_b = {t["name"] for t in cb.call("tools/list", {"run_id": "run_beta"})["tools"]}
            assert "hypothesis_dismiss" not in tools_b
            assert "blackboard_claim" in tools_b

        # 4. Trigger repeated candidate publishes in BOTH runs simultaneously:
        #    - run_alpha's stagnation diagnostic fires (repeat_limit=2) and policy.genome_alpha
        #      switches interaction to `synthesis`.
        #    - run_beta's stagnation diagnostic has repeat_limit=10, so run_beta stays on
        #      `independent_exploration` with ZERO cross-run interference!
        with SwarmClient.connect_unix(str(srv.paths.socket), token=user_token) as user:
            for _ in range(3):
                user.submit(
                    "run_alpha",
                    "candidate.publish",
                    {"candidate_id": "c1", "summary": "same draft"},
                )
                user.submit(
                    "run_beta",
                    "candidate.publish",
                    {"candidate_id": "c1", "summary": "same draft"},
                )

            ev_a = user.read_events("run_alpha")
            ev_b = user.read_events("run_beta")
            assert any(
                e["type"] == "diagnostic.raised" and e["payload"].get("diagnostic") == "stagnation"
                for e in ev_a
            )
            assert not any(
                e["type"] == "diagnostic.raised" and e["payload"].get("diagnostic") == "stagnation"
                for e in ev_b
            )
            final_a = user.snapshot("run_alpha")["projections"]
            final_b = user.snapshot("run_beta")["projections"]
            assert final_a["run_state"]["interaction_protocol"] == "synthesis"
            assert final_b["run_state"]["interaction_protocol"] == "independent_exploration"

        # 5. ReplayScrubber determinism proof on BOTH runs from persisted SQLite event logs!
        for rid in ("run_alpha", "run_beta"):
            run_id = RunId(rid)
            live_proj = srv.daemon.bus.state_store.projections(run_id).to_dict()
            scrubber = ReplayScrubber(run_id, srv.storage.load_events(run_id))
            replayed = scrubber.frame().projections.to_dict()
            assert replayed == live_proj
    finally:
        srv.close()
