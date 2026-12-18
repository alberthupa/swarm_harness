"""Pure Markdown structure check handlers (`markdown.*`)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from swarmh.verifier.checks._helpers import read_snapshot_text, require_rel_path
from swarmh.verifier.model import CheckScope, CheckSpec, Finding
from swarmh.verifier.ports import Subject

_ATX_HEADING_RE = re.compile(r"^\s*(#{1,6})\s+(.+?)\s*#*\s*$")


def _extract_sections(text: str) -> list[tuple[str, list[str]]]:
    sections: list[tuple[str, list[str]]] = []
    in_fence = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            if sections:
                sections[-1][1].append(line)
            continue
        if not in_fence:
            match = _ATX_HEADING_RE.match(line)
            if match is not None:
                sections.append((match.group(2).strip(), []))
                continue
        if sections:
            sections[-1][1].append(line)
    return sections


class MarkdownRequiredHeadingsCheck:
    kind: str = "markdown.required_headings"
    version: str = "1.0.0"
    scope: CheckScope = "artifact"

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        rel_path = require_rel_path(params)
        raw_headings = params.get("headings")
        if (
            not isinstance(raw_headings, (list, tuple))
            or not raw_headings
            or not all(isinstance(h, str) and h.strip() for h in raw_headings)
        ):
            msg = "markdown.required_headings requires a non-empty list of heading strings"
            raise ValueError(msg)
        return {
            "path": rel_path,
            "headings": [h.strip() for h in raw_headings],
            "case_sensitive": bool(params.get("case_sensitive", False)),
        }

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        rel_path = str(spec.params["path"])
        required = [str(h) for h in spec.params["headings"]]
        case_sensitive = bool(spec.params.get("case_sensitive", False))
        text_or_err = read_snapshot_text(subject, spec, rel_path)
        if isinstance(text_or_err, Finding):
            return text_or_err
        found = [title for title, _ in _extract_sections(text_or_err)]
        found_set = set(found) if case_sensitive else {t.lower() for t in found}
        missing = [h for h in required if (h if case_sensitive else h.lower()) not in found_set]
        if missing:
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="missing_headings",
                message=f"Markdown '{rel_path}' missing headings: {', '.join(missing[:5])}",
                evidence={"path": rel_path, "missing_headings": missing[:20]},
                visibility=spec.visibility,
            )
        return Finding(
            check_id=spec.id,
            kind=self.kind,
            status="pass",
            code="headings_present",
            message=f"Markdown '{rel_path}' contains all required headings",
            evidence={"path": rel_path, "heading_count": len(found)},
            visibility=spec.visibility,
        )


class MarkdownNoEmptySectionsCheck:
    kind: str = "markdown.no_empty_sections"
    version: str = "1.0.0"
    scope: CheckScope = "artifact"

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        return {"path": require_rel_path(params)}

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding:
        rel_path = str(spec.params["path"])
        text_or_err = read_snapshot_text(subject, spec, rel_path)
        if isinstance(text_or_err, Finding):
            return text_or_err
        sections = _extract_sections(text_or_err)
        empty = [title for title, body in sections if not any(line.strip() for line in body)]
        if empty:
            return Finding(
                check_id=spec.id,
                kind=self.kind,
                status="fail",
                code="empty_sections",
                message=f"Markdown '{rel_path}' has empty sections: {', '.join(empty[:5])}",
                evidence={"path": rel_path, "empty_sections": empty[:20]},
                visibility=spec.visibility,
            )
        return Finding(
            check_id=spec.id,
            kind=self.kind,
            status="pass",
            code="sections_non_empty",
            message=f"All sections in '{rel_path}' are non-empty",
            evidence={"path": rel_path, "section_count": len(sections)},
            visibility=spec.visibility,
        )


MARKDOWN_CHECKS = (
    MarkdownRequiredHeadingsCheck(),
    MarkdownNoEmptySectionsCheck(),
)

__all__ = [
    "MARKDOWN_CHECKS",
    "MarkdownNoEmptySectionsCheck",
    "MarkdownRequiredHeadingsCheck",
]
