"""Operator agent client: intent -> previewed primitives -> confirmed submission (M8-T4)."""

from swarm_harness.clients.operator.agent import (
    OperatorAgent,
    Preview,
    PreviewItem,
    run_operator_cli,
)
from swarm_harness.clients.operator.mcp_server import OperatorMcpServer
from swarm_harness.clients.operator.translator import (
    OperatorContext,
    ProposedCall,
    RuleTranslator,
    Translator,
)

__all__ = [
    "OperatorAgent",
    "OperatorContext",
    "OperatorMcpServer",
    "Preview",
    "PreviewItem",
    "ProposedCall",
    "RuleTranslator",
    "Translator",
    "run_operator_cli",
]
