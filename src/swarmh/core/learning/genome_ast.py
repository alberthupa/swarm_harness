"""Option-B SwarmGenome pure AST safety validator (M14, ADR 0026).

Re-exports the pure AST whitelist validator from `swarmh.core.domain.genome_ast` and adds
bundle-level verification helpers for `SwarmGenome` overlay sources.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping

from swarmh.core.domain.genome import SwarmGenome
from swarmh.core.domain.genome_ast import (
    ALLOWED_STDLIB_IMPORTS,
    FORBIDDEN_NAMES,
    MAX_OVERLAY_AST_NODES,
    GenomeAstViolation,
    inspect_plugin_source,
    validate_plugin_source,
)


def validate_genome_plugin_overlays(
    genome: SwarmGenome,
    overlay_files: Mapping[str, bytes],
    *,
    max_nodes: int = MAX_OVERLAY_AST_NODES,
) -> None:
    """Verify SHA-256 digests and AST safety for every Python plugin overlay in `genome`."""
    violations: list[str] = []
    for spec in genome.code_overlays.plugins:
        raw = overlay_files.get(spec.rel_path)
        if raw is None:
            violations.append(f"{spec.plugin_id}: missing overlay file '{spec.rel_path}'")
            continue
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != spec.sha256:
            violations.append(
                f"{spec.plugin_id}: sha256 mismatch for '{spec.rel_path}' "
                f"(expected {spec.sha256}, got {actual_sha})"
            )
            continue
        try:
            source = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            violations.append(f"{spec.plugin_id}: invalid UTF-8 in '{spec.rel_path}': {exc}")
            continue
        file_violations = inspect_plugin_source(source, max_nodes=max_nodes)
        for v in file_violations:
            violations.append(f"{spec.plugin_id} ({spec.rel_path}): {v}")
    if violations:
        raise GenomeAstViolation(violations)


__all__ = [
    "ALLOWED_STDLIB_IMPORTS",
    "FORBIDDEN_NAMES",
    "MAX_OVERLAY_AST_NODES",
    "GenomeAstViolation",
    "inspect_plugin_source",
    "validate_genome_plugin_overlays",
    "validate_plugin_source",
]
