"""Operator agent: NL -> previewed primitives -> confirmed submit via the bus (M8-T4)."""

from __future__ import annotations

import io
import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from swarmh.clients.cli.main import main as swarm_main
from swarmh.clients.operator import (
    OperatorAgent,
    OperatorContext,
    OperatorMcpServer,
    ProposedCall,
    RuleTranslator,
)
from swarmh.core.daemon.serve import LocalSwarmd
from swarmh.core.domain import Actor, ActorKind
from swarmh.sdk import SwarmClient
from swarmh.sdk.surface import load_surface

RUN = "run_operator_01"
AGENT_TOKEN = "agent-secret"

CORPUS: list[tuple[str, str]] = [
    ("approve", "approval.grant"),
    ("approve all", "approval.grant"),
    ("deny because it is too risky", "approval.deny"),
    ("pause the run for lunch", "run.pause"),
    ("resume", "run.resume"),
    ("stop the run", "run.terminate"),
    ("kill agent bo", "agent.kill"),
    ("nudge bo", "agent.nudge"),
    ("restart agent bo", "agent.restart"),
    ("evaluate the candidates", "evaluation.request"),
    ("decide now", "decision.request"),
    ("escalate: the agents disagree", "escalate"),
    ("switch to a mesh topology", "topology.reconfigure"),
    ("lock the topology", "lock.set"),
    ("unlock topology", "lock.clear"),
    ("set the budget to 50,000 tokens", "budget.set"),
    ("interaction.switch protocol=deliberation", "interaction.switch"),
]


@pytest.fixture
def swarmhd(tmp_path: Path) -> Iterator[LocalSwarmd]:
    server = LocalSwarmd(
        tmp_path / "state",
        session="fake",
        extra_principals={AGENT_TOKEN: Actor(kind=ActorKind.SWARM_AGENT, id="bo")},
    ).start()
    yield server
    server.close()


def _client(swarmhd: LocalSwarmd, name: str) -> SwarmClient:
    token = (
        AGENT_TOKEN
        if name == "agent"
        else (swarmhd.paths.tokens / f"{name}.token").read_text(encoding="utf-8").strip()
    )
    return SwarmClient.connect_unix(str(swarmhd.paths.socket), token=token, timeout=10)


@pytest.fixture
def run(swarmhd: LocalSwarmd) -> Iterator[tuple[SwarmClient, SwarmClient, SwarmClient]]:
    user, operator, agent = (_client(swarmhd, n) for n in ("user", "operator", "agent"))
    user.submit(RUN, "run.create", {"aim": "operate me", "approval_mode": "supervised"})
    yield user, operator, agent
    for c in (user, operator, agent):
        c.close()


@pytest.mark.integration
@pytest.mark.parametrize(("text", "primitive"), CORPUS)
def test_every_translation_is_valid_against_the_registry(
    run: tuple[SwarmClient, SwarmClient, SwarmClient], text: str, primitive: str
) -> None:
    _, operator, agent = run
    agent.submit(RUN, "topology.reconfigure", {"graph": "ring"})  # something to approve/deny
    op = OperatorAgent(operator)
    preview = op.preview(RUN, text)
    assert [item.call.primitive for item in preview.items] == [primitive] * len(preview.items)
    assert preview.items, text
    for item in preview.items:
        assert item.valid, (text, item.error)
        assert load_surface().get(item.call.primitive) is not None


@pytest.mark.integration
def test_preview_changes_nothing_and_execute_goes_through_the_bus_as_operator(
    run: tuple[SwarmClient, SwarmClient, SwarmClient],
) -> None:
    user, operator, _ = run
    before = user.read_events(RUN)
    op = OperatorAgent(operator)
    preview = op.preview(RUN, "lock the topology")
    assert user.read_events(RUN) == before

    replies = op.execute(preview.preview_id)
    assert [r["status"] for r in replies] == ["accepted"]
    locked = user.read_events(RUN)[-1]
    assert locked["type"] == "lock.updated"
    assert locked["actor"] == {"kind": "operator", "id": "operator"}
    # Confirming the same preview again replays the recorded outcome, not a second command.
    again = op.execute(preview.preview_id)
    assert again[0]["replayed"] is True
    assert len(user.read_events(RUN)) == len(before) + 1


@pytest.mark.integration
def test_invalid_translations_are_never_submitted(
    run: tuple[SwarmClient, SwarmClient, SwarmClient],
) -> None:
    user, operator, _ = run
    op = OperatorAgent(operator)
    before = len(user.read_events(RUN))
    preview = op.preview_calls(
        RUN,
        "bad",
        [
            ProposedCall("topology.reconfigure", {"graph": 7}),
            ProposedCall("made.up", {}),
            ProposedCall("run.pause", {}),
        ],
    )
    assert [i.valid for i in preview.items] == [False, False, True]
    assert "not in the registry" in (preview.items[1].error or "")
    replies = op.execute(preview.preview_id)
    assert len(replies) == 1  # only the valid run.pause was sent
    assert replies[0]["events"][0]["payload"]["primitive"] == "run.pause"
    assert len(user.read_events(RUN)) == before + 1


@pytest.mark.integration
def test_operator_has_no_privileged_path(
    run: tuple[SwarmClient, SwarmClient, SwarmClient],
) -> None:
    user, operator, _ = run
    op = OperatorAgent(operator)
    # The user restricts the operator; the bus enforces it.
    user.submit(RUN, "approval.configure", {"operator_denied_primitives": ["run.terminate"]})
    replies = op.execute(op.preview(RUN, "stop the run").preview_id)
    assert replies[0]["status"] == "rejected"
    assert replies[0]["error_code"] == "operator_not_delegated"
    # And it cannot widen its own rights.
    widen = op.preview_calls(
        RUN, "widen", [ProposedCall("approval.configure", {"operator_denied_primitives": []})]
    )
    assert widen.items[0].valid  # well-formed ...
    assert op.execute(widen.preview_id)[0]["error_code"] == "actor_not_permitted"  # ... refused


@pytest.mark.unit
def test_rule_translator_maps_pending_approvals_and_falls_back_to_explicit_syntax() -> None:
    ctx = OperatorContext(run_id=RUN, pending_approvals=["cmd_a", "cmd_b"])
    t = RuleTranslator()
    assert [c.params for c in t.translate("approve all", ctx)] == [
        {"command_id": "cmd_a"},
        {"command_id": "cmd_b"},
    ]
    assert t.translate("approve cmd_b", ctx)[0].params == {"command_id": "cmd_b"}
    assert t.translate("deny cmd_a: too slow", ctx)[0].params == {
        "command_id": "cmd_a",
        "reason": "too slow",
    }
    assert t.translate("make me a sandwich", ctx) == []
    assert t.translate("propose topology.reconfigure graph=star", ctx)[0].mode == "proposal"


@pytest.mark.integration
def test_mcp_operator_previews_then_confirms(
    run: tuple[SwarmClient, SwarmClient, SwarmClient],
) -> None:
    user, operator, _ = run
    server = OperatorMcpServer(operator)
    lines = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "topology_reconfigure",
                "arguments": {"run_id": RUN, "params": {"graph": "star"}},
            },
        },
    ]
    stdin = io.StringIO("".join(json.dumps(m) + "\n" for m in lines))
    stdout = io.StringIO()
    before = len(user.read_events(RUN))
    server.serve(stdin, stdout)
    replies = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert [r["id"] for r in replies] == [1, 2, 3]  # the notification got no reply
    assert "confirm_preview" in replies[0]["result"]["instructions"]
    tools = {t["name"]: t for t in replies[1]["result"]["tools"]}
    public = {p.name for p in load_surface().public()}
    concierge_tools = {
        "confirm_preview",
        "operator_request",
        "ledger_advise",
        "ledger_query",
        "run_plan",
        "run_create_preview",
        "runs_list",
        "run_snapshot",
        "run_events_tail",
        "scoreboard_status",
        "approvals_list",
        "agents_probe",
    }
    assert concierge_tools <= set(tools)
    primitive_tools = {t["title"] for n, t in tools.items() if n not in concierge_tools}
    assert primitive_tools == public
    assert "confirm_preview" in tools
    preview = replies[2]["result"]["structuredContent"]
    assert preview["items"][0]["valid"] is True
    assert len(user.read_events(RUN)) == before  # preview only

    confirm = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "confirm_preview",
                "arguments": {"preview_id": preview["preview_id"]},
            },
        }
    )
    assert confirm is not None
    assert confirm["result"]["structuredContent"]["executed"][0]["status"] == "accepted"
    assert user.read_events(RUN)[-1]["actor"]["kind"] == "operator"
    twice = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "confirm_preview",
                "arguments": {"preview_id": preview["preview_id"]},
            },
        }
    )
    assert twice is not None and twice["result"]["isError"] is True


@pytest.mark.integration
def test_swarm_operator_cli_previews_and_executes(
    swarmhd: LocalSwarmd, run: tuple[SwarmClient, SwarmClient, SwarmClient]
) -> None:
    user, _, _ = run
    out = io.StringIO()
    argv = ["--state-dir", str(swarmhd.paths.state_dir), "--no-autostart", "operator", RUN]
    code = swarm_main([*argv, "lock the topology", "--yes"], out=out)
    assert code == 0, out.getvalue()
    assert "[ok ] lock.set(dimension='topology')" in out.getvalue()
    last = user.read_events(RUN)[-1]
    assert (last["type"], last["actor"]["kind"]) == ("lock.updated", "operator")

    out = io.StringIO()
    assert swarm_main([*argv, "make me a sandwich"], out=out) == 2
    assert "no primitive matches" in out.getvalue()
