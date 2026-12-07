"""M9-T5 integration: `run.fork --at-seq N --apply ...` on a real git forest (arch §13.4).

DoD (project.md §6 M9): fork reproduces and diverges correctly from `repo.bundle`.
- reproduces: the child's log folded to N equals the parent's state at N (ids aside), and every
  tree is restored from the bundle at its seq-N head into the child's own directory;
- diverges: the applied primitive gives the child a different decision than the parent's, and
  later parent work never leaks into the child;
- durable: a fork interrupted after `run.forked` is finished on restart.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from swarm_harness.adapters.harness_fake import FakeHarnessDriver
from swarm_harness.adapters.session_fake import FakeSessionAdapter
from swarm_harness.adapters.storage_sqlite import SqliteStorageAdapter
from swarm_harness.adapters.workspace_git import GitWorkspaceAdapter
from swarm_harness.core.daemon import SwarmDaemon
from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandReply,
    CommandStatus,
    Envelope,
    EnvelopeId,
    PrimitiveMode,
    RunId,
    RunProjectionSet,
)
from swarm_harness.core.kernel import fold_events
from tests.contract.workspace_conformance import make_fixture_repo

RUN = RunId("run_m9_fork")
CHILD = RunId("run_m9_fork-fork-1")
USER = Actor(kind=ActorKind.USER, id="albert")
SEED = {"README.md": "# parser\n", "src/parse.py": "def parse(x):\n    return x\n"}
VOTERS = ["ada", "bo", "lead"]


class Driver:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.project = Path(make_fixture_repo(tmp / "project", SEED))
        self.storage = SqliteStorageAdapter(tmp / "store")
        self.workspace = GitWorkspaceAdapter(tmp / "runs")
        self.daemon = self._boot()
        self.n = 0

    def _boot(self) -> SwarmDaemon:
        return SwarmDaemon(
            storage=self.storage,
            session_port=FakeSessionAdapter(),
            drivers={"codex": FakeHarnessDriver("codex")},
            workspace=self.workspace,
            monitor_staleness=False,
        )

    def restart(self) -> None:
        self.daemon.close()
        self.daemon = self._boot()

    def __call__(
        self,
        actor: Actor | str,
        primitive: str,
        params: dict[str, Any] | None = None,
        *,
        run: RunId = RUN,
    ) -> CommandReply:
        self.n += 1
        who = actor if isinstance(actor, Actor) else Actor(ActorKind.SWARM_AGENT, actor)
        return self.daemon.bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId(f"env_f_{self.n:04d}"),
                command_id=CommandId(f"cmd_f_{self.n:04d}"),
                run_id=run,
                actor=who,
                mode=PrimitiveMode.COMMAND,
                primitive=primitive,
                params=params or {},
            )
        )

    def proj(self, run: RunId = RUN) -> RunProjectionSet:
        return self.daemon.bus.state_store.projections(run)

    def edit_and_commit(self, agent: str, rel: str, text: str) -> str:
        view = Path(self.proj().workspace.views[agent]["path"])
        (view / rel).parent.mkdir(parents=True, exist_ok=True)
        (view / rel).write_text(text, encoding="utf-8")
        ok(self(agent, "tree.commit", {"tree_id": f"agent-{agent}", "message": rel}))
        return str(self.proj().workspace.trees[f"agent-{agent}"]["head"])


def ok(reply: CommandReply) -> CommandReply:
    assert reply.status is CommandStatus.ACCEPTED, (reply.reason, reply.error_code)
    return reply


@pytest.fixture
def d(tmp_path: Path) -> Iterator[Driver]:
    drv = Driver(tmp_path)
    try:
        yield drv
    finally:
        drv.daemon.close()
        drv.storage.close()


def _mid_run_state(d: Driver) -> int:
    """Two candidates with split peer support, a forest, and a bundle. Returns N."""
    ok(d(USER, "run.create", {"aim": "speed up parse()", "approval_mode": "autonomous"}))
    ok(d(USER, "workspace.init", {"source": str(d.project)}))
    for agent in ("ada", "bo"):
        ok(d(USER, "workspace.isolate", {"agent_id": agent}))
    roster = [{"agent_id": a, "harness": "codex", "model": "default"} for a in VOTERS]
    ok(d(USER, "agents.expand", {"agents": roster}))
    ok(d(USER, "topology.reconfigure", {"graph": "blackboard"}))
    for agent, cand in (("ada", "cand-a"), ("bo", "cand-b")):
        d.edit_and_commit(agent, f"{agent}.txt", f"{agent} v1\n")
        ok(
            d(
                agent,
                "candidate.publish",
                {"candidate_id": cand, "summary": f"{agent} draft", "tree_id": f"agent-{agent}"},
            )
        )
    # cand-a: bo + lead approve (2/3); cand-b: ada approves (1/3).
    ok(d("bo", "candidate.approve", {"candidate_id": "cand-a", "revision": 1}))
    ok(d("lead", "candidate.approve", {"candidate_id": "cand-a", "revision": 1}))
    ok(d("ada", "candidate.approve", {"candidate_id": "cand-b", "revision": 1}))
    ok(d(USER, "workspace.bundle", {"reason": "pre-decision checkpoint"}))
    return d.storage.last_seq(RUN)


def _normalized(proj: RunProjectionSet, run_id: str, *, as_run: str) -> str:
    """Projections as JSON with only run/event ids re-keyed (paths stay: they are data)."""
    raw = json.dumps(proj.as_projection_map(), sort_keys=True)
    return raw.replace(f'"{run_id}"', f'"{as_run}"').replace(f"ev_{run_id}_", f"ev_{as_run}_")


def test_fork_reproduces_state_at_n_and_diverges_under_the_applied_primitive(d: Driver) -> None:
    n = _mid_run_state(d)
    heads_at_n = d.proj().workspace.heads()

    # Parent continues past N: majority picks cand-a, and ada keeps working.
    ok(d(USER, "decision.switch", {"protocol": "majority", "config": {"voters": VOTERS}}))
    ok(d(USER, "decision.request", {"reason": "pick"}))
    parent_decision = [e for e in d.storage.load_events(RUN) if e.type == "decision.completed"]
    assert parent_decision[-1].payload["selected_candidate_id"] == "cand-a"
    later_head = d.edit_and_commit("ada", "ada.txt", "ada v2 (after the fork point)\n")

    # Counterfactual: the same state at N, but the decision is unanimity.
    reply = ok(
        d(
            USER,
            "run.fork",
            {
                "at_seq": n,
                "config_overrides": {
                    "decision": {"protocol": "unanimity", "config": {"voters": VOTERS}}
                },
                "apply": [{"primitive": "decision.request", "params": {"reason": "pick"}}],
            },
        )
    )
    assert reply.result["child_run_id"] == str(CHILD)
    child_events = d.storage.load_events(CHILD)

    # 1. Reproduces: the copied prefix folds to the parent's exact state at N.
    assert [e.type for e in child_events[:n]] == [
        e.type for e in d.storage.load_events(RUN, up_to_seq=n)
    ]
    parent_at_n = fold_events(RUN, d.storage.load_events(RUN, up_to_seq=n))
    child_at_n = fold_events(CHILD, child_events[:n])
    assert _normalized(parent_at_n, str(RUN), as_run=str(CHILD)) == _normalized(
        child_at_n, str(CHILD), as_run=str(CHILD)
    )
    seeded = child_events[n]
    assert seeded.type == "run.fork.seeded"
    assert seeded.payload["parent_run_id"] == str(RUN) and seeded.payload["at_seq"] == n

    # 2. The forest is restored from repo.bundle at the seq-N heads, in the child's own dir.
    child_ws = d.proj(CHILD).workspace
    assert child_ws.heads() == heads_at_n
    assert child_ws.heads()["agent-ada"] != later_head
    for tid, tree in child_ws.trees.items():
        path = Path(str(tree["path"]))
        assert str(CHILD) in str(path) and path.is_dir(), tid
    ada_tree = Path(str(child_ws.trees["agent-ada"]["path"]))
    assert (ada_tree / "ada.txt").read_text(encoding="utf-8") == "ada v1\n"

    # 3. Diverges: unanimity cannot pick either candidate; the parent's majority picked cand-a.
    child_decisions = [e for e in d.storage.load_events(CHILD) if e.type == "decision.completed"]
    assert len(child_decisions) == 1
    assert child_decisions[0].payload["accepted"] is False
    assert child_decisions[0].payload["protocol"] == "unanimity"

    # 4. Lineage, and the child owns no parent session.
    assert d.proj().run_state.lineage["children"][0]["child_run_id"] == str(CHILD)
    lineage = d.proj(CHILD).run_state.lineage
    assert (lineage["parent_run_id"], lineage["forked_at_seq"]) == (str(RUN), n)
    for rec in d.proj(CHILD).roster.agents.values():
        assert rec.session_id is None and rec.status == "lost"
    # The parent is untouched by the fork: its own decision stands, nothing was seeded into it.
    parent_types = [e.type for e in d.storage.load_events(RUN)]
    assert "run.fork.seeded" not in parent_types
    assert [e.payload.get("selected_candidate_id") for e in parent_decision] == ["cand-a"]


def test_fork_needs_a_bundle_covering_its_forest_and_a_valid_seq(d: Driver) -> None:
    ok(d(USER, "run.create", {"aim": "x", "approval_mode": "autonomous"}))
    ok(d(USER, "workspace.init", {"source": str(d.project)}))
    reply = d(USER, "run.fork", {})
    assert reply.status is CommandStatus.REJECTED
    assert reply.error_code == "no_bundle_covering_seq"
    reply = d(USER, "run.fork", {"at_seq": 999})
    assert reply.error_code == "invalid_fork_seq"
    ok(d(USER, "workspace.bundle", {}))
    ok(d(USER, "run.fork", {"child_run_id": "run_m9_fork-alt"}))
    reply = d(USER, "run.fork", {"child_run_id": "run_m9_fork-alt"})
    assert reply.error_code == "fork_target_exists"


def test_interrupted_fork_is_finished_on_restart(d: Driver) -> None:
    n = _mid_run_state(d)
    d.daemon.fork_service.close()  # the crash: `run.forked` commits, the child is never seeded
    ok(
        d(
            USER,
            "run.fork",
            {
                "at_seq": n,
                "config_overrides": {
                    "decision": {"protocol": "majority", "config": {"voters": VOTERS}}
                },
            },
        )
    )
    assert d.storage.last_seq(CHILD) == 0

    d.restart()
    events = d.storage.load_events(CHILD)
    assert [e.type for e in events[n : n + 2]] == ["run.fork.seeded", "decision.switched"]
    assert d.proj(CHILD).workspace.heads() == d.proj().workspace.heads()
    d.restart()  # idempotent: a second boot re-seeds and re-applies nothing
    again = [e.type for e in d.storage.load_events(CHILD)]
    assert again.count("run.fork.seeded") == 1
    assert again.count("decision.switched") == [e.type for e in events].count("decision.switched")
