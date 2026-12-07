"""Process diagnostic plugins (M9-T4, arch_summary.md §12.3)."""

from swarm_harness.plugins.diagnostic.builtin import (
    DiagnosticBase,
    ExcessiveCommunicationDiagnostic,
    MinorityNeglectDiagnostic,
    PrematureConvergenceDiagnostic,
    StagnationDiagnostic,
    approx_tokens,
    create_builtin_diagnostic_plugins,
    jaccard,
)

__all__ = [
    "DiagnosticBase",
    "ExcessiveCommunicationDiagnostic",
    "MinorityNeglectDiagnostic",
    "PrematureConvergenceDiagnostic",
    "StagnationDiagnostic",
    "approx_tokens",
    "create_builtin_diagnostic_plugins",
    "jaccard",
]
