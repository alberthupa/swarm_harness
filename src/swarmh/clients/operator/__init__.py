"""Operator agent client: intent -> previewed primitives -> confirmed submission (M8-T4)."""

from swarmh.clients.operator.agent import (
    OperatorAgent,
    Preview,
    PreviewItem,
    run_operator_cli,
)
from swarmh.clients.operator.mcp_server import OperatorMcpServer
from swarmh.clients.operator.translator import (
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
