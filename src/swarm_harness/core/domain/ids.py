"""Typed domain identifiers."""

from __future__ import annotations

from typing import NewType

RunId = NewType("RunId", str)
PhaseId = NewType("PhaseId", str)
AgentId = NewType("AgentId", str)
EventId = NewType("EventId", str)
CommandId = NewType("CommandId", str)
EnvelopeId = NewType("EnvelopeId", str)
CandidateId = NewType("CandidateId", str)
EvalId = NewType("EvalId", str)

__all__ = [
    "AgentId",
    "CandidateId",
    "CommandId",
    "EnvelopeId",
    "EvalId",
    "EventId",
    "PhaseId",
    "RunId",
]
