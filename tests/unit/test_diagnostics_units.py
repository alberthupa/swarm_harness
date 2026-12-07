"""Pure units behind the M9-T4 process diagnostics and their opt-in adaptive triggers."""

from __future__ import annotations

from collections.abc import Mapping

import pytest

from swarm_harness.core.domain import Actor, ActorKind, Event, EventId, RunId
from swarm_harness.plugins.diagnostic import approx_tokens, jaccard
from swarm_harness.plugins.policy import (
    DEFAULT_ADAPTIVE_RULES,
    DIAGNOSTIC_ADAPTIVE_RULES,
    evaluate_rule_table,
)


def _raised(diagnostic: str, suggested: Mapping[str, object] | None) -> Event:
    payload: dict[str, object] = {
        "diagnostic": diagnostic,
        "kind": "k",
        "severity": "warning",
        "subject": "s",
        "evidence": {},
    }
    if suggested is not None:
        payload["suggested_primitive"] = suggested
    return Event(
        event_id=EventId("ev_diag"),
        run_id=RunId("run_u"),
        seq=9,
        type="diagnostic.raised",
        timestamp="2026-12-07T18:00:00Z",
        actor=Actor(kind=ActorKind.SERVICE, id=f"diagnostic:{diagnostic}"),
        payload=payload,
    )


@pytest.mark.unit
def test_similarity_and_token_estimates_are_deterministic() -> None:
    assert jaccard("Cache parse results!", "cache PARSE results") == 1.0
    assert jaccard("a b", "c d") == 0.0
    assert jaccard("", "") == 1.0
    assert approx_tokens("") == 0
    assert approx_tokens("abcde") == 2


@pytest.mark.unit
def test_diagnostic_rules_adopt_the_suggested_trigger_only_when_opted_in() -> None:
    reopen = {"primitive": "hypothesis.reopen", "params": {"hypothesis_id": "H1", "reason": "r"}}
    event = _raised("minority_neglect", reopen)
    assert evaluate_rule_table(DEFAULT_ADAPTIVE_RULES, {}, event) == ()
    (proposal,) = evaluate_rule_table(DIAGNOSTIC_ADAPTIVE_RULES, {}, event)
    assert proposal.primitive.name == "hypothesis.reopen"
    assert dict(proposal.primitive.params) == {"hypothesis_id": "H1", "reason": "r"}
    assert proposal.cause == event.event_id
    # A finding without a suggestion proposes nothing.
    assert evaluate_rule_table(DIAGNOSTIC_ADAPTIVE_RULES, {}, _raised("stagnation", None)) == ()
