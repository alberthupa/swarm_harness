"""M7-T4 integration: cwd rebind strategies across a workspace switch (arch §10.5, ADR 0015).

DoD (project.md): a fake harness with a cached realpath survives a workspace switch.

Agents run in a stable view path (`trees/view/<agent>`, a symlink). Switching an agent's tree
re-points the symlink. A `symlink_live` harness re-resolves its cwd every turn and follows; a
`respawn_with_handoff` harness resolved its real cwd once at startup, so the core restarts it in
the new tree with a continuation brief. The fake session models both behaviours faithfully.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from swarm_harness.adapters.harness_fake import FakeHarnessDriver
from swarm_harness.adapters.session_fake import FakeSessionAdapter
from swarm_harness.adapters.storage_memory import InMemoryStorageAdapter
from swarm_harness.adapters.workspace_fake import FakeWorkspaceAdapter
from swarm_harness.core.daemon import SwarmDaemon
from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandReply,
    CommandStatus,
    Envelope,
    EnvelopeId,
    Event,
    HarnessLaunchRequest,
    PrimitiveMode,
    RunId,
    WorkspaceProjection,
)
from swarm_harness.core.planes.execution import CWD_REBIND_REASON

RUN = RunId("run_m7_rebind")
USER = Actor(kind=ActorKind.USER, id="albert")
CACHED = {"cwd_rebind_strategy": "respawn_with_handoff"}


@dataclass
class Rig:
    daemon: SwarmDaemon
    sessions: FakeSessionAdapter
    storage: InMemoryStorageAdapter
    tmp: Path
    seq: int = 0

    def __call__(self, primitive: str, params: dict[str, Any]) -> CommandReply:
        self.seq += 1
        reply = self.daemon.bus.dispatch(
            Envelope(
                envelope_id=EnvelopeId(f"env_r_{self.seq:04d}"),
                command_id=CommandId(f"cmd_r_{self.seq:04d}"),
                run_id=RUN,
                actor=USER,
                mode=PrimitiveMode.COMMAND,
                primitive=primitive,
                params=params,
            )
        )
        assert reply.status is CommandStatus.ACCEPTED, (reply.reason, reply.error_code)
        return reply

    @property
    def forest(self) -> WorkspaceProjection:
        manager = self.daemon.workspace_manager
        assert manager is not None
        return manager.forest(RUN)

    def tree_path(self, tree_id: str) -> str:
        return os.path.realpath(str(self.forest.trees[tree_id]["path"]))

    def session(self, agent_id: str) -> str:
        sid = self.daemon.agent_manager.session_id_for(RUN, agent_id)
        assert sid is not None
        return sid

    def events(self, etype: str) -> list[Event]:
        return [e for e in self.storage.load_events(RUN) if e.type == etype]


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Rig]:
    project = tmp_path / "project"
    project.mkdir()
    (project / "main.py").write_text("print('hi')\n", encoding="utf-8")
    sessions = FakeSessionAdapter()
    storage = InMemoryStorageAdapter()
    daemon = SwarmDaemon(
        storage=storage,
        session_port=sessions,
        drivers={
            "codex": FakeHarnessDriver("codex"),  # symlink_live
            "claude": FakeHarnessDriver("claude", descriptor_overrides=CACHED),
        },
        workspace=FakeWorkspaceAdapter(tmp_path / "runs"),
        monitor_staleness=False,
    )
    r = Rig(daemon, sessions, storage, tmp_path)
    r("run.create", {"aim": "switch trees", "approval_mode": "autonomous"})
    r("workspace.init", {"source": str(project)})
    try:
        yield r
    finally:
        daemon.close()


def _spawn_isolated(rig: Rig, agents: dict[str, str]) -> None:
    for agent_id in agents:
        rig("workspace.isolate", {"agent_id": agent_id})
    rig(
        "agents.expand",
        {"agents": [{"agent_id": a, "harness": h, "model": "default"} for a, h in agents.items()]},
    )


def test_the_fake_models_a_cached_realpath_harness(tmp_path: Path) -> None:
    """Control: re-pointing the view alone leaves a cached-cwd session in the old tree."""
    ws = FakeWorkspaceAdapter(tmp_path / "runs")
    (tmp_path / "p").mkdir()
    run = RunId("run_ctrl")
    ws.init_run(run, source=str(tmp_path / "p"))
    old = ws.create(run, "old", base_ref="base")
    new = ws.create(run, "new", base_ref="base")
    view = ws.bind_view(run, "ada", "old")
    sessions = FakeSessionAdapter()
    cached = FakeHarnessDriver("claude", descriptor_overrides=CACHED)
    live = FakeHarnessDriver("codex")
    sids = {}
    for name, driver in (("cached", cached), ("live", live)):
        plan = driver.resolve_launch(_launch(run, name, view))
        sids[name] = sessions.spawn(plan.spawn_spec)

    ws.bind_view(run, "ada", "new")
    assert sessions.effective_cwd(sids["cached"]) == os.path.realpath(old.path), "stale"
    assert sessions.effective_cwd(sids["live"]) == os.path.realpath(new.path), "follows"


def _launch(run: RunId, agent_id: str, cwd: str) -> HarnessLaunchRequest:
    return HarnessLaunchRequest(run_id=run, agent_id=agent_id, model="default", cwd=cwd)


def test_cached_realpath_harness_is_respawned_into_the_new_tree(rig: Rig) -> None:
    _spawn_isolated(rig, {"ada": "claude", "bo": "codex"})
    view = {a: str(rig.forest.views[a]["path"]) for a in ("ada", "bo")}
    ada_s1, bo_s1 = rig.session("ada"), rig.session("bo")
    assert rig.sessions.effective_cwd(ada_s1) == rig.tree_path("agent-ada")
    assert rig.sessions.effective_cwd(bo_s1) == rig.tree_path("agent-bo")

    rig("tree.create", {"name": "integration", "base_ref": "base", "kind": "integration"})
    rig("workspace.share", {"agent_ids": ["ada", "bo"], "workspace_id": "integration"})
    integration = rig.tree_path("integration")
    commit = str(rig.forest.trees["integration"]["head"])

    assigned = {e.payload["agent_id"]: e.payload for e in rig.events("workspace.assigned")[-2:]}
    assert assigned["ada"]["rebind"] == "respawn_with_handoff"
    assert assigned["bo"]["rebind"] == "symlink_live"
    assert assigned["ada"]["previous_tree_id"] == "agent-ada"
    assert assigned["ada"]["commit"] == commit

    # Cached-realpath harness: a new session, started in the new tree, gets a continuation.
    ada_s2 = rig.session("ada")
    assert ada_s2 != ada_s1
    live = {st.session_id for st in rig.sessions.list_sessions(run_id=RUN)}
    assert ada_s1 not in live, "the stale session was stopped and removed"
    assert rig.sessions.effective_cwd(ada_s2) == integration
    (restarted,) = rig.events("agent.restarted")
    assert restarted.payload["reason"] == CWD_REBIND_REASON
    brief = str(restarted.payload["continuation"])
    assert "integration" in brief and commit[:12] in brief
    assert rig.sessions.received_messages(ada_s2) == (brief,)
    assert rig.sessions.cwd_at_delivery(ada_s2) == (integration,), "brief lands in the new tree"
    roster = rig.daemon.bus.state_store.projections(RUN).roster.agents
    assert roster["ada"].options["cwd"] == view["ada"]
    assert roster["ada"].restarts == 1

    # Live-symlink harness: same session, its cwd followed the view.
    assert rig.session("bo") == bo_s1
    assert rig.sessions.effective_cwd(bo_s1) == integration
    assert roster["bo"].restarts == 0

    # Re-assigning the same tree is a no-op for the session.
    rig("workspace.share", {"agent_ids": ["ada"], "workspace_id": "integration"})
    assert rig.events("workspace.assigned")[-1].payload["rebind"] == "none"
    assert rig.session("ada") == ada_s2
    assert len(rig.events("agent.restarted")) == 1


def test_an_agent_not_running_in_its_view_is_respawned_even_if_live(rig: Rig) -> None:
    elsewhere = rig.tmp / "elsewhere"
    elsewhere.mkdir()
    rig(
        "agents.expand",
        {
            "agents": [
                {
                    "agent_id": "cy",
                    "harness": "codex",
                    "model": "default",
                    "options": {"cwd": str(elsewhere)},
                }
            ]
        },
    )
    cy_s1 = rig.session("cy")
    assert rig.sessions.effective_cwd(cy_s1) == os.path.realpath(elsewhere)

    # isolate creates the tree first; the assignment happens when that op is recorded.
    rig("workspace.isolate", {"agent_id": "cy"})
    (assigned,) = rig.events("workspace.assigned")
    assert assigned.payload["rebind"] == "respawn_with_handoff"
    cy_s2 = rig.session("cy")
    assert cy_s2 != cy_s1
    assert rig.sessions.effective_cwd(cy_s2) == rig.tree_path("agent-cy")
    assert rig.daemon.bus.state_store.projections(RUN).roster.agents["cy"].options["cwd"] == str(
        assigned.payload["view_path"]
    )


def test_spawn_spec_cwd_is_the_stable_view_path(rig: Rig) -> None:
    _spawn_isolated(rig, {"ada": "claude"})
    spawned = rig.events("agent.spawned")[-1]
    assert spawned.payload["options"]["cwd"] == rig.forest.views["ada"]["path"]
    assert spawned.payload["resolved_settings"]["cwd"] == rig.forest.views["ada"]["path"]
    assert spawned.payload["resolved_settings"]["cwd_rebind_strategy"] == "respawn_with_handoff"
