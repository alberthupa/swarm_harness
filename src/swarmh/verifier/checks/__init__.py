"""Built-in pure deterministic check implementations."""

from __future__ import annotations

from swarmh.verifier.checks.filesystem import FILESYSTEM_CHECKS
from swarmh.verifier.checks.json_checks import JSON_CHECKS
from swarmh.verifier.checks.markdown_checks import MARKDOWN_CHECKS
from swarmh.verifier.checks.run_checks import RUN_CHECKS
from swarmh.verifier.checks.script_checks import SCRIPT_CHECKS
from swarmh.verifier.checks.tabular_checks import TABULAR_CHECKS
from swarmh.verifier.checks.text_checks import TEXT_CHECKS
from swarmh.verifier.ports import CheckHandler

BUILTIN_CHECKS: tuple[CheckHandler, ...] = (
    *FILESYSTEM_CHECKS,
    *JSON_CHECKS,
    *TEXT_CHECKS,
    *MARKDOWN_CHECKS,
    *TABULAR_CHECKS,
    *RUN_CHECKS,
    *SCRIPT_CHECKS,
)

__all__ = [
    "BUILTIN_CHECKS",
    "FILESYSTEM_CHECKS",
    "JSON_CHECKS",
    "MARKDOWN_CHECKS",
    "RUN_CHECKS",
    "SCRIPT_CHECKS",
    "TABULAR_CHECKS",
    "TEXT_CHECKS",
]
