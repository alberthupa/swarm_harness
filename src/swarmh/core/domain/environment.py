"""Environment fingerprinting and harness version parsing (M12, ADR 0024).

Pure domain helpers (stdlib only, zero I/O). Harness drivers parse their `--version` output
through `parse_version_output`, and the run registry + RSI lifecycle stamp runs and genomes
with deterministic `EnvironmentFingerprint` digests keyed on `(harness_id, major.minor, model_id)`.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

_SEMVER_RE = re.compile(r"\bv?(\d+\.\d+(?:\.\d+)?(?:[-+][A-Za-z0-9._-]+)?)\b")
_MAJOR_MINOR_RE = re.compile(r"^v?(\d+\.\d+)")


def parse_version_output(text: str) -> str:
    """Extract a clean version token from a CLI tool's `--version` output.

    Handles leading warnings (e.g. `WARNING: ...`), prefixes (`codex-cli 0.179.0`, `v1.2.3`),
    and parenthetical suffixes (`2.1.339 (Claude Code)`). Returns `'unknown'` if empty.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return "unknown"
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    # Prefer lines that do not look like warnings/errors.
    non_warning = [
        line for line in lines if not line.lower().startswith(("warning:", "warn:", "error:"))
    ]
    candidates = non_warning or lines
    for line in candidates:
        match = _SEMVER_RE.search(line)
        if match is not None:
            return match.group(1)
    # Fallback: last non-empty token on the last non-warning line.
    tokens = candidates[-1].split()
    return tokens[-1].lstrip("v") if tokens else "unknown"


def major_minor_version(version: str) -> str:
    """Normalize a harness version to `major.minor` (or `'unknown'`)."""
    raw = (version or "").strip()
    if not raw or raw.lower() == "unknown":
        return "unknown"
    match = _MAJOR_MINOR_RE.match(raw)
    if match is not None:
        return match.group(1)
    return raw


@dataclass(frozen=True, slots=True)
class EnvironmentFingerprint:
    """Canonical stamp of the `(harness, version, model)` execution environment."""

    harnesses: Mapping[str, str]
    models: tuple[str, ...]

    def __post_init__(self) -> None:
        normalized_harnesses = {
            str(k): major_minor_version(str(v))
            for k, v in sorted(self.harnesses.items())
            if str(k).strip()
        }
        object.__setattr__(self, "harnesses", MappingProxyType(normalized_harnesses))
        object.__setattr__(
            self,
            "models",
            tuple(sorted({str(m).strip() for m in self.models if str(m).strip()})),
        )

    def canonical_payload(self) -> dict[str, Any]:
        return {
            "harnesses": dict(self.harnesses),
            "models": list(self.models),
        }

    def digest(self) -> str:
        raw = json.dumps(self.canonical_payload(), sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        return f"env:{hashlib.sha256(raw).hexdigest()[:16]}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "fingerprint": self.digest(),
            "harnesses": dict(self.harnesses),
            "models": list(self.models),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EnvironmentFingerprint:
        raw_h = data.get("harnesses")
        harnesses = {str(k): str(v) for k, v in raw_h.items()} if isinstance(raw_h, Mapping) else {}
        raw_m = data.get("models")
        models = tuple(str(m) for m in raw_m) if isinstance(raw_m, (list, tuple)) else ()
        return cls(harnesses=harnesses, models=models)


def compute_environment_fingerprint(
    pairings: Iterable[tuple[str, str, str]],
) -> str | None:
    """Compute a deterministic `env:<16-hex>` digest from `(harness_id, version, model_id)` rows.

    Returns `None` when no pairings are present.
    """
    harnesses: dict[str, str] = {}
    models: set[str] = set()
    for harness_id, harness_version, model_id in pairings:
        h = str(harness_id).strip()
        v = str(harness_version).strip()
        m = str(model_id).strip()
        if h and (h not in harnesses or harnesses[h] == "unknown"):
            # Prefer a non-unknown version if multiple pairings share the harness.
            harnesses[h] = major_minor_version(v)
        if m:
            models.add(m)
    if not harnesses and not models:
        return None
    return EnvironmentFingerprint(harnesses=harnesses, models=tuple(sorted(models))).digest()


__all__ = [
    "EnvironmentFingerprint",
    "compute_environment_fingerprint",
    "major_minor_version",
    "parse_version_output",
]
