"""Architecture & runtime authority guard: Producer != Evaluator for RSI (M17, ADR 0026).

Proves both statically (AST) and at runtime (MCP + ControlGateway authority boundary) that:
1. `core/daemon/proposer.py` can NEVER invoke or reference post-hypothesis stage transitions
   (`fork_anchor_verified`, `canary`, `promoted_default`, `transition`,
   `record_verdict_and_advance`, `rollback_default`, or `MetaVerifier`).
2. `RsiProposerMcpServer` (`rsi_proposer` pack) exposes strictly read-only tools and rejects any
   unknown/write tool call.
3. A `swarm_agent` principal connected to `LocalSwarmd` is denied `rsi.rollback` and receives
   strictly holdout-redacted `rsi.failure_clusters` and `rsi.memory_lookup` payloads.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from swarmh.clients.agent_tool.rsi_mcp import RSI_PROPOSER_TOOLS, RsiProposerMcpServer
from swarmh.core.daemon.serve import LocalSwarmd
from swarmh.core.domain import (
    BUILTIN_DEFAULT_GENOME,
    Actor,
    ActorKind,
    MetaVerdictRow,
    RunLedgerEntry,
    RunRow,
)
from swarmh.core.learning import GenomeLifecycleManager
from swarmh.sdk import RpcError, SwarmClient

REPO_ROOT = Path(__file__).resolve().parents[2]
PROPOSER_PATH = REPO_ROOT / "src" / "swarmh" / "core" / "daemon" / "proposer.py"

FORBIDDEN_PROPOSER_SYMBOLS = frozenset(
    {
        "STAGE_FORK_ANCHOR_VERIFIED",
        "STAGE_CANARY",
        "STAGE_PROMOTED_DEFAULT",
        "STAGE_SUPERSEDED",
        "STAGE_ROLLED_BACK",
        "transition",
        "record_verdict_and_advance",
        "rollback_default",
        "MetaVerifier",
        "meta_verifier",
    }
)

FORBIDDEN_STAGE_LITERALS = frozenset(
    {
        "fork_anchor_verified",
        "canary",
        "promoted_default",
        "superseded",
        "rolled_back",
    }
)


@pytest.mark.arch
def test_proposer_ast_cannot_advance_genome_stages() -> None:
    """AST guard: `proposer.py` may ONLY register `hypothesis` — never advance stages."""
    source = PROPOSER_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(PROPOSER_PATH))
    violations: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if "meta_verifier" in alias.name:
                    violations.append(f"line {node.lineno}: imports '{alias.name}'")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if "meta_verifier" in mod:
                violations.append(f"line {node.lineno}: imports from '{mod}'")
            for alias in node.names:
                if alias.name in FORBIDDEN_PROPOSER_SYMBOLS:
                    violations.append(f"line {node.lineno}: imports forbidden '{alias.name}'")
        elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_PROPOSER_SYMBOLS:
            violations.append(f"line {node.lineno}: accesses '.{node.attr}'")
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_PROPOSER_SYMBOLS:
            violations.append(f"line {node.lineno}: references '{node.id}'")
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value in FORBIDDEN_STAGE_LITERALS
        ):
            violations.append(
                f"line {node.lineno}: contains forbidden stage literal '{node.value}'"
            )

    assert violations == [], f"proposer.py violated Producer!=Evaluator boundary: {violations}"


@pytest.mark.arch
def test_rsi_proposer_mcp_and_daemon_enforce_read_only_and_holdout_redaction(
    tmp_path: Path,
) -> None:
    """Runtime authority guard: proposer agents have read-only, holdout-redacted RSI access."""
    # Verify static MCP tool manifest is strictly the 3 read-only tools.
    tool_names = [t["name"] for t in RSI_PROPOSER_TOOLS]
    assert tool_names == [
        "rsi_failure_clusters",
        "rsi_memory_lookup",
        "rsi_validate_genome",
    ]
    for tool in RSI_PROPOSER_TOOLS:
        ann = tool["annotations"]
        assert ann["readOnlyHint"] is True
        assert ann["destructiveHint"] is False

    state = tmp_path / "state"
    lhome = tmp_path / "learning"
    agent_tok = "proposer-agent-test-token"
    srv = LocalSwarmd(
        state,
        session="fake",
        learning_home=lhome,
        extra_principals={agent_tok: Actor(kind=ActorKind.SWARM_AGENT, id="proposer_agent")},
    ).start()
    try:
        user_tok = (srv.paths.tokens / "user.token").read_text(encoding="utf-8").strip()
        # Seed one quarantined holdout run + one public failed run + one holdout verdict.
        with SwarmClient.connect_unix(str(srv.paths.socket), token=user_tok) as uclient:
            uclient.submit(
                "run_holdout_secret",
                "run.create",
                {
                    "aim": "SECRET_HOLDOUT_AIM_DO_NOT_LEAK",
                    "approval_mode": "autonomous",
                    "metadata": {"quarantined": True, "task_category": "bugfix"},
                },
            )
            uclient.submit(
                "run_public_fail",
                "run.create",
                {
                    "aim": "public failing run",
                    "approval_mode": "autonomous",
                    "metadata": {"task_category": "bugfix"},
                },
            )
            uclient.submit(
                "run_public_fail",
                "agent.spawn",
                {
                    "agent_id": "proposer_agent",
                    "harness": "fake",
                    "model": "fake-model-default",
                },
            )

        # Insert ledger rows directly via daemon ledger to test redaction & authority.
        srv.ledger.upsert_run(
            RunLedgerEntry(
                run=RunRow(
                    run_id="run_holdout_secret",
                    parent_run_id=None,
                    created_at_ms=1000,
                    finished_at_ms=2000,
                    task_category="bugfix",
                    repo_fingerprint=None,
                    raw_aim="SECRET_HOLDOUT_AIM_DO_NOT_LEAK",
                    hardened_charter="",
                    control_model="static",
                    outcome="aborted",
                    selected_candidate_id=None,
                    final_best_score=0.0,
                    constraints_ok=False,
                    verified=False,
                    total_wall_ms=1000,
                    total_tokens=9000,
                    total_cost_usd=0.80,
                    phase_count=1,
                    trajectory_signature="mesh/debate/truth_wins",
                    seed=0,
                    base_commit=None,
                    last_seq=10,
                    stall_count=3,
                )
            )
        )
        srv.ledger.upsert_run(
            RunLedgerEntry(
                run=RunRow(
                    run_id="run_public_fail",
                    parent_run_id=None,
                    created_at_ms=3000,
                    finished_at_ms=4500,
                    task_category="bugfix",
                    repo_fingerprint=None,
                    raw_aim="public failing run",
                    hardened_charter="",
                    control_model="static",
                    outcome="aborted",
                    selected_candidate_id=None,
                    final_best_score=0.1,
                    constraints_ok=False,
                    verified=True,
                    total_wall_ms=1500,
                    total_tokens=4000,
                    total_cost_usd=0.65,
                    phase_count=1,
                    trajectory_signature="star/peer_review/majority",
                    seed=1,
                    base_commit=None,
                    last_seq=12,
                    stall_count=2,
                )
            )
        )
        mgr = GenomeLifecycleManager(srv.ledger)
        mgr.register_hypothesis(BUILTIN_DEFAULT_GENOME, task_category="bugfix")
        srv.ledger.record_meta_verdict(
            MetaVerdictRow(
                verdict_id="v_holdout_1",
                genome_id=BUILTIN_DEFAULT_GENOME.genome_id,
                incumbent_genome_id=None,
                tier="holdouts",
                accepted=False,
                rejection_reason="SECRET_HOLDOUT_PATH_FAILURE",
                failing_dimension="verified_success",
                pareto_json='{"task_aim": "SECRET_HOLDOUT_AIM_DO_NOT_LEAK"}',
                created_at_ms=5000,
            )
        )

        # Connect as `swarm_agent` (`proposer_agent`).
        with SwarmClient.connect_unix(str(srv.paths.socket), token=agent_tok) as aclient:
            # 1. `swarm_agent` is strictly forbidden from calling user-only `rsi.rollback`.
            with pytest.raises(RpcError):
                aclient.rsi_rollback(BUILTIN_DEFAULT_GENOME.genome_id)

            # 2. Wrap `aclient` in `RsiProposerMcpServer` and exercise every MCP tool.
            mcp = RsiProposerMcpServer(aclient)
            listed = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
            assert listed is not None
            assert [t["name"] for t in listed["result"]["tools"]] == tool_names

            # Forbidden write tool call is rejected cleanly.
            bad_call = mcp.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "rsi_rollback", "arguments": {"genome_id": "x"}},
                }
            )
            assert bad_call is not None
            assert bad_call["result"]["isError"] is True

            # `rsi_failure_clusters` sees public failing run, NEVER sees quarantined holdout run!
            fc_reply = mcp.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "rsi_failure_clusters",
                        "arguments": {"task_category": "bugfix"},
                    },
                }
            )
            assert fc_reply is not None
            fc_body = fc_reply["result"]["structuredContent"]
            fc_text = str(fc_body)
            assert "run_public_fail" in fc_text
            assert "run_holdout_secret" not in fc_text
            assert "SECRET_HOLDOUT_AIM" not in fc_text

            # `rsi_memory_lookup` redacts quarantined holdout verdict details!
            mem_reply = mcp.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "rsi_memory_lookup",
                        "arguments": {"task_category": "bugfix"},
                    },
                }
            )
            assert mem_reply is not None
            mem_text = str(mem_reply["result"]["structuredContent"])
            assert "SECRET_HOLDOUT_AIM_DO_NOT_LEAK" not in mem_text
            assert "SECRET_HOLDOUT_PATH_FAILURE" not in mem_text

            # `rsi_validate_genome` catches duplicate genome hash!
            val_reply = mcp.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "rsi_validate_genome",
                        "arguments": {"genome": BUILTIN_DEFAULT_GENOME.to_dict()},
                    },
                }
            )
            assert val_reply is not None
            val_data = val_reply["result"]["structuredContent"]
            assert val_data["valid"] is False
            assert val_data["duplicate"] is True
    finally:
        srv.close()
