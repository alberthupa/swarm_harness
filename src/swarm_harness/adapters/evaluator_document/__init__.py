"""Document-rules artifact evaluator adapter (M6-T6)."""

from swarm_harness.adapters.evaluator_document.adapter import (
    DEFAULT_REQUIRED_HEADINGS,
    DocumentLoader,
    DocumentRulesEvaluator,
    InMemoryDocuments,
    workspace_loader,
)

__all__ = [
    "DEFAULT_REQUIRED_HEADINGS",
    "DocumentLoader",
    "DocumentRulesEvaluator",
    "InMemoryDocuments",
    "workspace_loader",
]
