"""Pure internal protocols and in-memory snapshot implementation for `swarmh.verifier`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from swarmh.verifier.canonical import sha256_bytes, sha256_canonical
from swarmh.verifier.model import (
    CheckScope,
    CheckSpec,
    CommandResult,
    Finding,
    RunFacts,
    Verdict,
)


@runtime_checkable
class SnapshotView(Protocol):
    """Read-only, bounded view over allowed files of one pinned subject."""

    def list_paths(self) -> tuple[str, ...]: ...

    def exists(self, rel_path: str) -> bool: ...

    def stat_size(self, rel_path: str) -> int | None: ...

    def read_bytes(self, rel_path: str, *, max_bytes: int | None = None) -> bytes | None: ...

    def read_text(self, rel_path: str, *, encoding: str = "utf-8") -> str | None: ...


@runtime_checkable
class CommandExecutor(Protocol):
    """Optional executor injected by the adapter to run operator-pinned trusted scripts.

    `swarmh.verifier` itself never spawns processes; when `command_executor` is None,
    script checks deterministically report `executor_unavailable`.
    """

    def execute(
        self,
        script_path: str,
        args: tuple[str, ...],
        env: Mapping[str, str],
        timeout_seconds: float,
        *,
        expected_sha256: str | None = None,
        allow_network: bool = False,
        env_passthrough: tuple[str, ...] = (),
    ) -> CommandResult: ...


@dataclass(frozen=True, slots=True)
class Subject:
    """Immutable subject supplied to `CheckHandler.evaluate`."""

    scope: CheckScope
    snapshot: SnapshotView | None = None
    run_facts: RunFacts | None = None
    command_executor: CommandExecutor | None = None
    protected_path_violations: tuple[str, ...] = ()
    limits: Mapping[str, int | float] = field(default_factory=lambda: MappingProxyType({}))


@runtime_checkable
class CheckHandler(Protocol):
    """Pure, stateless check implementation registered in `CheckRegistry`."""

    @property
    def kind(self) -> str: ...

    @property
    def version(self) -> str: ...

    @property
    def scope(self) -> CheckScope: ...

    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]: ...

    def evaluate(self, subject: Subject, spec: CheckSpec) -> Finding: ...


@dataclass(frozen=True, slots=True)
class ScoringOutcome:
    """Verdict and basis-point score computed centrally by a `ScoringPolicy`."""

    verdict: Verdict
    score_bps: int
    required_passed: int
    required_total: int


@runtime_checkable
class ScoringPolicy(Protocol):
    """Pluggable central scoring and verdict aggregation policy."""

    @property
    def name(self) -> str: ...

    def validate_config(self, config: Mapping[str, Any]) -> Mapping[str, Any]: ...

    def score(
        self,
        findings: Sequence[Finding],
        specs_by_id: Mapping[str, CheckSpec],
        *,
        protected_path_violations: Sequence[str],
        config: Mapping[str, Any],
        metrics: Mapping[str, float],
    ) -> ScoringOutcome: ...


def _normalize_mem_path(path: str) -> str:
    cleaned = path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


class InMemorySnapshotView:
    """Pure, deterministic in-memory `SnapshotView` for zero-I/O engine tests and fixtures."""

    def __init__(self, files: Mapping[str, bytes | str]) -> None:
        normalized: dict[str, bytes] = {}
        for raw_path, content in sorted(files.items()):
            rel = _normalize_mem_path(raw_path)
            if not rel:
                continue
            data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
            normalized[rel] = data
        self._files: dict[str, bytes] = normalized
        self._sorted_paths: tuple[str, ...] = tuple(sorted(normalized.keys()))

    def list_paths(self) -> tuple[str, ...]:
        return self._sorted_paths

    def exists(self, rel_path: str) -> bool:
        return _normalize_mem_path(rel_path) in self._files

    def stat_size(self, rel_path: str) -> int | None:
        data = self._files.get(_normalize_mem_path(rel_path))
        return len(data) if data is not None else None

    def read_bytes(self, rel_path: str, *, max_bytes: int | None = None) -> bytes | None:
        data = self._files.get(_normalize_mem_path(rel_path))
        if data is None:
            return None
        if max_bytes is not None and len(data) > max_bytes:
            return data[:max_bytes]
        return data

    def read_text(self, rel_path: str, *, encoding: str = "utf-8") -> str | None:
        data = self._files.get(_normalize_mem_path(rel_path))
        if data is None:
            return None
        return data.decode(encoding)

    def manifest_digest(self) -> str:
        """Compute canonical SHA-256 manifest digest of all stored files."""
        entries = [
            {
                "path": path,
                "mode": "100644",
                "size": len(self._files[path]),
                "sha256": sha256_bytes(self._files[path]),
            }
            for path in self._sorted_paths
        ]
        return sha256_canonical(entries)


__all__ = [
    "CheckHandler",
    "CommandExecutor",
    "InMemorySnapshotView",
    "ScoringOutcome",
    "ScoringPolicy",
    "SnapshotView",
    "Subject",
]
