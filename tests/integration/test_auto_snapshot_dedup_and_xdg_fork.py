"""M15 integration test: landmark auto-snapshot dedup + XDG bundle archive + counterfactual fork."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from swarmh.adapters.workspace_git import GitWorkspaceAdapter
from swarmh.core.daemon.bench import load_meta_portfolio, run_fork_bench
from swarmh.core.daemon.serve import LocalSwarmd
from swarmh.core.domain import (
    BUILTIN_DEFAULT_GENOME,
    GenomeLayers,
    PhaseSpec,
    RunId,
    SwarmGenome,
    TrajectoryLayer,
)
from swarmh.sdk import SwarmClient


def _init_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, check=True)


@pytest.mark.integration
def test_auto_snapshot_dedup_archives_to_xdg_and_restores_after_workspace_deletion(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    state_dir = tmp_path / "state"
    srv = LocalSwarmd(
        state_dir,
        session="fake",
        workspace=GitWorkspaceAdapter(state_dir / "workspaces"),
    ).start()
    try:
        user_token = (srv.paths.tokens / "user.token").read_text(encoding="utf-8").strip()
        with SwarmClient.connect_unix(str(srv.paths.socket), token=user_token) as user:
            rid = "run_autosnap_01"
            user.submit(
                rid,
                "run.create",
                {
                    "aim": "Fix parser bug under isolated forest",
                    "approval_mode": "autonomous",
                    "working_dir": str(repo),
                },
            )
            user.submit(rid, "objective.propose", {"statement": "Fix parser bug"})
            user.submit(
                rid,
                "config.propose",
                {
                    "topology": "blackboard",
                    "interaction": "independent_exploration",
                    "decision": "truth_wins",
                    "control_policy": "static",
                    "agents": [
                        {
                            "agent_id": "a1",
                            "role": "explorer",
                            "harness": "fake",
                            "model": "fake-model-default",
                        },
                        {
                            "agent_id": "a2",
                            "role": "explorer",
                            "harness": "fake",
                            "model": "fake-model-default",
                        },
                    ],
                    "control_policy_config": {
                        "workspace_mode": "isolated_forest",
                        "diagnostic_configs": {"stagnation": {"repeat_limit": 2}},
                    },
                },
            )

            # Commit work on agent a1's isolated worktree.
            snap = user.snapshot(rid)["projections"]
            a1_tree_id = snap["workspace"]["views"]["a1"]["tree_id"]
            a1_tree_path = Path(snap["workspace"]["trees"][a1_tree_id]["path"])
            (a1_tree_path / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            user.submit(rid, "tree.commit", {"tree_id": a1_tree_id, "message": "a1 draft"})

            # 1. Trigger stagnation diagnostic -> auto-snapshot #1 captures the commit.
            for _ in range(3):
                user.submit(
                    rid,
                    "candidate.publish",
                    {"candidate_id": "c1", "summary": "repeated draft"},
                )

            # 2. Trigger decision.completed(accepted=False) AND run.terminated(no_consensus)
            #    WITHOUT any new git commits -> HEAD digest is unchanged, so ZERO duplicate
            #    `workspace.bundled` events are rewritten!
            user.submit(rid, "decision.request", {"reason": "no verified eval"})
            user.submit(rid, "run.terminate", {"outcome": "aborted", "reason": "stalled"})

            events = user.read_events(rid)
            bundled_events = [e for e in events if e["type"] == "workspace.bundled"]
            assert len(bundled_events) == 1, (
                f"expected 1 deduplicated bundle, got {len(bundled_events)}"
            )
            assert srv.daemon.workspace_manager is not None
            assert srv.daemon.workspace_manager.auto_snapshot_skips(RunId(rid)) >= 2

            # 3. Archived bundle + events.jsonl + manifest exist in XDG `bundles/<rid>/`.
            xdg_bundle_dir = srv.paths.bundles / rid
            assert (xdg_bundle_dir / "repo.bundle").is_file()
            assert (xdg_bundle_dir / "events.jsonl").is_file()
            assert (xdg_bundle_dir / "manifest.json").is_file()

            # 4. Completely DELETE local `.swarmh/workspaces/`!
            shutil.rmtree(srv.paths.workspaces)
            assert not srv.paths.workspaces.exists()

            # 5. Live ForkService transparently restores the multi-tree git forest from XDG!
            fork_seq = bundled_events[-1]["seq"]
            fork_res = user.submit(
                rid,
                "run.fork",
                {
                    "at_seq": fork_seq,
                    "child_run_id": "run_autosnap_01_fork",
                    "purpose": "counterfactual",
                    "config_overrides": {"interaction": {"protocol": "synthesis"}},
                },
            )
            assert fork_res["status"] == "accepted", fork_res
            child_snap = user.snapshot("run_autosnap_01_fork")["projections"]
            assert a1_tree_id in child_snap["workspace"]["trees"]
            restored_file = Path(child_snap["workspace"]["trees"][a1_tree_id]["path"]) / "app.py"
            assert restored_file.read_text(encoding="utf-8") == "VALUE = 2\n"

        # 6. Portfolio Tier-1 (`forks`) + `run_fork_bench` restores from XDG into a cold bench!
        portfolio = load_meta_portfolio(srv.paths.resolved_learning_home)
        assert any(f.run_id == rid for f in portfolio.forks)

        cand_genome = SwarmGenome.build(
            layers=GenomeLayers(
                trajectories=TrajectoryLayer(
                    opening=PhaseSpec("blackboard", "peer_review", "majority")
                )
            )
        )
        fork_bench = run_fork_bench(
            srv.paths.bundles,
            run_id=rid,
            incumbent_genome=BUILTIN_DEFAULT_GENOME,
            candidate_genome=cand_genome,
            at_seq=fork_seq,
        )
        assert fork_bench["arms"]["incumbent"]["fork_status"] == "accepted"
        assert fork_bench["arms"]["candidate"]["fork_status"] == "accepted"
        assert a1_tree_id in fork_bench["arms"]["candidate"]["restored_trees"]
        assert fork_bench["arms"]["candidate"]["interaction"] == "peer_review"
    finally:
        srv.close()
