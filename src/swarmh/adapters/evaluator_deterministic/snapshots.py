"""`SnapshotView` adapters over clean-room directories and `SnapshotReader` ports."""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath

from swarmh.core.domain import RunId, SnapshotReader
from swarmh.verifier import DEFAULT_LIMITS


def _safe_rel(rel_path: str) -> str | None:
    cleaned = rel_path.replace("\\", "/").strip()
    if not cleaned or "\x00" in cleaned or cleaned.startswith("/"):
        return None
    parts = [p for p in cleaned.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    return str(PurePosixPath(*parts))


class ReadOnlyDirView:
    """`SnapshotView` over a materialized clean-room directory (rejecting symlinks & escapes)."""

    def __init__(self, root: Path) -> None:
        self._root = root.resolve()
        paths: list[str] = []
        if self._root.is_dir():
            for dirpath, dirnames, filenames in os.walk(self._root, followlinks=False):
                dirnames[:] = sorted(d for d in dirnames if not (Path(dirpath) / d).is_symlink())
                base = Path(dirpath)
                for fname in sorted(filenames):
                    full = base / fname
                    if full.is_symlink() or not full.is_file():
                        continue
                    rel = full.relative_to(self._root).as_posix()
                    paths.append(rel)
        self._paths: tuple[str, ...] = tuple(sorted(paths))
        self._path_set: frozenset[str] = frozenset(self._paths)

    def _resolve(self, rel_path: str) -> Path | None:
        safe = _safe_rel(rel_path)
        if safe is None or safe not in self._path_set:
            return None
        candidate = (self._root / safe).resolve()
        try:
            candidate.relative_to(self._root)
        except ValueError:
            return None
        if candidate.is_symlink() or not candidate.is_file():
            return None
        return candidate

    def list_paths(self) -> tuple[str, ...]:
        return self._paths

    def exists(self, rel_path: str) -> bool:
        return self._resolve(rel_path) is not None

    def stat_size(self, rel_path: str) -> int | None:
        target = self._resolve(rel_path)
        if target is None:
            return None
        return target.stat().st_size

    def read_bytes(self, rel_path: str, *, max_bytes: int | None = None) -> bytes | None:
        target = self._resolve(rel_path)
        if target is None:
            return None
        if max_bytes is not None:
            with target.open("rb") as fh:
                return fh.read(max_bytes)
        return target.read_bytes()

    def read_text(self, rel_path: str, *, encoding: str = "utf-8") -> str | None:
        data = self.read_bytes(rel_path)
        if data is None:
            return None
        return data.decode(encoding)


class SnapshotReaderView:
    """`SnapshotView` backed directly by a `SnapshotReader` at a single pinned commit ref."""

    def __init__(
        self,
        reader: SnapshotReader,
        run_id: RunId,
        ref: str,
        *,
        max_file_bytes: int | None = None,
    ) -> None:
        self._reader = reader
        self._run_id = run_id
        self._ref = ref
        self._max_file_bytes = (
            max_file_bytes if max_file_bytes is not None else int(DEFAULT_LIMITS["max_file_bytes"])
        )
        entries = reader.manifest(run_id, ref)
        self._sizes: dict[str, int] = {
            e.path: e.size for e in entries if e.mode in {"100644", "100755"}
        }
        self._paths: tuple[str, ...] = tuple(sorted(self._sizes.keys()))

    def list_paths(self) -> tuple[str, ...]:
        return self._paths

    def exists(self, rel_path: str) -> bool:
        safe = _safe_rel(rel_path)
        return safe is not None and safe in self._sizes

    def stat_size(self, rel_path: str) -> int | None:
        safe = _safe_rel(rel_path)
        return self._sizes.get(safe) if safe is not None else None

    def read_bytes(self, rel_path: str, *, max_bytes: int | None = None) -> bytes | None:
        safe = _safe_rel(rel_path)
        if safe is None or safe not in self._sizes:
            return None
        cap = (
            min(max_bytes, self._max_file_bytes) if max_bytes is not None else self._max_file_bytes
        )
        return self._reader.read_bytes(self._run_id, self._ref, safe, max_bytes=cap)

    def read_text(self, rel_path: str, *, encoding: str = "utf-8") -> str | None:
        data = self.read_bytes(rel_path)
        if data is None:
            return None
        return data.decode(encoding)


__all__ = ["ReadOnlyDirView", "SnapshotReaderView"]
