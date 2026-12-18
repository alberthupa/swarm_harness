"""Clean-room snapshot assembly, protected-path firewall, and canonical input digests."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from swarmh.core.domain import (
    RunId,
    SnapshotEntry,
    SnapshotReader,
    is_allowed_path,
    is_protected_path,
)
from swarmh.verifier import DEFAULT_LIMITS, sha256_canonical

_IGNORED_DIRS: frozenset[str] = frozenset({".git", "__pycache__", ".pytest_cache", ".mypy_cache"})
_ALLOWED_REGULAR_MODES: frozenset[str] = frozenset({"100644", "100755"})


class CleanRoomSecurityError(ValueError):
    """Raised when a snapshot contains a symlink, path escape, special file, or limit breach."""

    def __init__(self, message: str, *, code: str, path: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.path = path


@dataclass(frozen=True, slots=True)
class CleanRoomBuildResult:
    """Result of assembling a clean room with full reproducibility digests & provenance."""

    clean_room_dir: Path
    base_manifest_digest: str
    protected_changes_digest: str
    input_digest: str
    protected_path_violations: tuple[str, ...]
    manifest: tuple[SnapshotEntry, ...]
    provenance: str  # "pinned_snapshot" | "unpinned_workdir"


def _validate_safe_rel_path(raw_path: str) -> str:
    if not raw_path or "\x00" in raw_path:
        raise CleanRoomSecurityError(
            f"Invalid empty or NUL path: {raw_path!r}",
            code="path_escape",
            path=raw_path,
        )
    norm = raw_path.replace("\\", "/")
    if norm.startswith("/"):
        raise CleanRoomSecurityError(
            f"Absolute path rejected in clean room: {raw_path!r}",
            code="path_escape",
            path=raw_path,
        )
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise CleanRoomSecurityError(
            f"Path traversal rejected in clean room: {raw_path!r}",
            code="path_escape",
            path=raw_path,
        )
    return str(PurePosixPath(*parts))


def _validate_entry(entry: SnapshotEntry) -> SnapshotEntry:
    safe_path = _validate_safe_rel_path(entry.path)
    if entry.mode == "120000":
        raise CleanRoomSecurityError(
            f"Symlink rejected in clean room: '{safe_path}'",
            code="symlink_rejected",
            path=safe_path,
        )
    if entry.mode not in _ALLOWED_REGULAR_MODES:
        raise CleanRoomSecurityError(
            f"Unsupported file mode '{entry.mode}' for '{safe_path}'",
            code="unsupported_file_type",
            path=safe_path,
        )
    return SnapshotEntry(path=safe_path, mode=entry.mode, size=entry.size, sha256=entry.sha256)


def _manifest_digest(entries: Sequence[SnapshotEntry]) -> str:
    return sha256_canonical(
        [
            {"path": e.path, "mode": e.mode, "size": e.size, "sha256": e.sha256}
            for e in sorted(entries, key=lambda item: item.path)
        ]
    )


def _extract_limits(limits: Mapping[str, int | float] | None) -> tuple[int, int, int]:
    merged = {**DEFAULT_LIMITS, **(dict(limits) if limits is not None else {})}
    return (
        int(merged["max_files"]),
        int(merged["max_file_bytes"]),
        int(merged["max_total_bytes"]),
    )


def _write_clean_file(root: Path, rel_path: str, data: bytes, mode: str) -> None:
    dst = (root / rel_path).resolve()
    root_resolved = root.resolve()
    try:
        dst.relative_to(root_resolved)
    except ValueError as exc:
        raise CleanRoomSecurityError(
            f"Target path escapes clean room root: '{rel_path}'",
            code="path_escape",
            path=rel_path,
        ) from exc
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(data)
    if mode == "100755":
        dst.chmod(0o755)
    else:
        dst.chmod(0o644)


def build_clean_room_from_snapshot(
    snapshot_reader: SnapshotReader,
    run_id: RunId,
    *,
    base_ref: str,
    candidate_ref: str,
    clean_room_dir: Path,
    allowed_paths: Sequence[str],
    protected_paths: Sequence[str],
    limits: Mapping[str, int | float] | None = None,
) -> CleanRoomBuildResult:
    """Assemble clean room from immutable `SnapshotReader` refs (`base_ref` + `candidate_ref`)."""
    max_files, max_file_bytes, max_total_bytes = _extract_limits(limits)

    raw_base = snapshot_reader.manifest(run_id, base_ref)
    raw_cand = snapshot_reader.manifest(run_id, candidate_ref)

    base_map: dict[str, SnapshotEntry] = {}
    for entry in raw_base:
        validated = _validate_entry(entry)
        base_map[validated.path] = validated

    cand_map: dict[str, SnapshotEntry] = {}
    for entry in raw_cand:
        validated = _validate_entry(entry)
        cand_map[validated.path] = validated

    base_entries = tuple(base_map[p] for p in sorted(base_map))
    base_manifest_digest = _manifest_digest(base_entries)

    # Decide which ref supplies each path in the final clean room, and record protected changes.
    protected_changes: list[dict[str, str]] = []
    protected_violations: set[str] = set()
    final_sources: dict[str, tuple[str, SnapshotEntry]] = {}

    all_paths = sorted(set(base_map) | set(cand_map))
    for rel_path in all_paths:
        base_e = base_map.get(rel_path)
        cand_e = cand_map.get(rel_path)
        protected = is_protected_path(rel_path, protected_paths)

        if base_e is not None and cand_e is None:
            # Candidate deleted this file.
            if protected:
                protected_violations.add(rel_path)
                protected_changes.append({"path": rel_path, "change": "deleted"})
                final_sources[rel_path] = (base_ref, base_e)
            elif not is_allowed_path(rel_path, allowed_paths, protected_paths):
                # Deletion outside allowed_paths is ignored; restore base.
                final_sources[rel_path] = (base_ref, base_e)
            # Else: allowed deletion -> omitted from clean room.
            continue

        if base_e is None and cand_e is not None:
            # Candidate added this file.
            if protected:
                protected_violations.add(rel_path)
                protected_changes.append({"path": rel_path, "change": "added"})
            elif is_allowed_path(rel_path, allowed_paths, protected_paths):
                final_sources[rel_path] = (candidate_ref, cand_e)
            continue

        assert base_e is not None and cand_e is not None
        changed = (base_e.sha256 != cand_e.sha256) or (base_e.mode != cand_e.mode)
        if not changed:
            final_sources[rel_path] = (base_ref, base_e)
            continue
        if protected:
            protected_violations.add(rel_path)
            protected_changes.append({"path": rel_path, "change": "modified"})
            final_sources[rel_path] = (base_ref, base_e)
        elif is_allowed_path(rel_path, allowed_paths, protected_paths):
            final_sources[rel_path] = (candidate_ref, cand_e)
        else:
            final_sources[rel_path] = (base_ref, base_e)

    # Enforce file count and byte budgets BEFORE materializing bytes.
    if len(final_sources) > max_files:
        raise CleanRoomSecurityError(
            f"Snapshot contains {len(final_sources)} files, exceeding max_files={max_files}",
            code="limit_exceeded",
        )
    total_bytes = 0
    for rel_path, (_, entry) in sorted(final_sources.items()):
        if entry.size > max_file_bytes:
            raise CleanRoomSecurityError(
                f"File '{rel_path}' ({entry.size} bytes) exceeds max_file_bytes={max_file_bytes}",
                code="limit_exceeded",
                path=rel_path,
            )
        total_bytes += entry.size
        if total_bytes > max_total_bytes:
            raise CleanRoomSecurityError(
                f"Clean-room total size exceeds max_total_bytes={max_total_bytes}",
                code="limit_exceeded",
                path=rel_path,
            )

    clean_room_dir.mkdir(parents=True, exist_ok=True)
    final_entries: list[SnapshotEntry] = []
    for rel_path in sorted(final_sources):
        src_ref, entry = final_sources[rel_path]
        data = snapshot_reader.read_bytes(run_id, src_ref, rel_path, max_bytes=max_file_bytes)
        if data is None:
            raise CleanRoomSecurityError(
                f"Pinned object '{rel_path}' missing at ref '{src_ref}'",
                code="missing_pinned_object",
                path=rel_path,
            )
        actual_sha = hashlib.sha256(data).hexdigest()
        if actual_sha != entry.sha256:
            raise CleanRoomSecurityError(
                f"Digest mismatch reading '{rel_path}' from ref '{src_ref}'",
                code="digest_mismatch",
                path=rel_path,
            )
        _write_clean_file(clean_room_dir, rel_path, data, entry.mode)
        final_entries.append(entry)

    protected_changes.sort(key=lambda item: (item["path"], item["change"]))
    protected_changes_digest = sha256_canonical(protected_changes)
    assembled_manifest_digest = _manifest_digest(final_entries)
    input_digest = sha256_canonical(
        {
            "assembled_manifest_digest": assembled_manifest_digest,
            "base_manifest_digest": base_manifest_digest,
            "protected_changes_digest": protected_changes_digest,
        }
    )

    return CleanRoomBuildResult(
        clean_room_dir=clean_room_dir,
        base_manifest_digest=base_manifest_digest,
        protected_changes_digest=protected_changes_digest,
        input_digest=input_digest,
        protected_path_violations=tuple(sorted(protected_violations)),
        manifest=tuple(final_entries),
        provenance="pinned_snapshot",
    )


def _scan_host_dir(
    root: Path,
    *,
    max_files: int,
    max_file_bytes: int,
) -> dict[str, tuple[Path, SnapshotEntry]]:
    files: dict[str, tuple[Path, SnapshotEntry]] = {}
    if not root.exists():
        return files
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_DIRS)
        base = Path(dirpath)
        for dname in list(dirnames):
            dpath = base / dname
            if dpath.is_symlink():
                rel_d = _validate_safe_rel_path(dpath.relative_to(root).as_posix())
                raise CleanRoomSecurityError(
                    f"Symlink directory rejected in clean room: '{rel_d}'",
                    code="symlink_rejected",
                    path=rel_d,
                )
        for fname in sorted(filenames):
            full = base / fname
            rel = _validate_safe_rel_path(full.relative_to(root).as_posix())
            st = full.lstat()
            if stat.S_ISLNK(st.st_mode):
                raise CleanRoomSecurityError(
                    f"Symlink rejected in clean room: '{rel}'",
                    code="symlink_rejected",
                    path=rel,
                )
            if not stat.S_ISREG(st.st_mode):
                raise CleanRoomSecurityError(
                    f"Special non-regular file rejected in clean room: '{rel}'",
                    code="unsupported_file_type",
                    path=rel,
                )
            if st.st_size > max_file_bytes:
                raise CleanRoomSecurityError(
                    f"File '{rel}' ({st.st_size} bytes) exceeds max_file_bytes={max_file_bytes}",
                    code="limit_exceeded",
                    path=rel,
                )
            if len(files) >= max_files:
                raise CleanRoomSecurityError(
                    f"Directory contains more than max_files={max_files} files",
                    code="limit_exceeded",
                    path=rel,
                )
            raw = full.read_bytes()
            mode = "100755" if (st.st_mode & 0o111) else "100644"
            files[rel] = (
                full,
                SnapshotEntry(
                    path=rel,
                    mode=mode,
                    size=len(raw),
                    sha256=hashlib.sha256(raw).hexdigest(),
                ),
            )
    return files


def build_clean_room_from_dirs(
    base_dir: Path | None,
    candidate_dir: Path | None,
    clean_room_dir: Path,
    *,
    allowed_paths: Sequence[str],
    protected_paths: Sequence[str],
    limits: Mapping[str, int | float] | None = None,
    provenance: str = "unpinned_workdir",
) -> CleanRoomBuildResult:
    """Assemble clean room from host directories (fallback for non-forest/conformance use)."""
    max_files, max_file_bytes, max_total_bytes = _extract_limits(limits)
    eff_base = base_dir if base_dir is not None else candidate_dir
    base_map = (
        _scan_host_dir(eff_base, max_files=max_files, max_file_bytes=max_file_bytes)
        if eff_base is not None
        else {}
    )
    cand_map = (
        _scan_host_dir(candidate_dir, max_files=max_files, max_file_bytes=max_file_bytes)
        if (candidate_dir is not None and base_dir is not None)
        else base_map
    )

    base_entries = tuple(base_map[p][1] for p in sorted(base_map))
    base_manifest_digest = _manifest_digest(base_entries)

    protected_changes: list[dict[str, str]] = []
    protected_violations: set[str] = set()
    final_sources: dict[str, tuple[Path, SnapshotEntry]] = {}

    for rel_path in sorted(set(base_map) | set(cand_map)):
        base_item = base_map.get(rel_path)
        cand_item = cand_map.get(rel_path)
        protected = is_protected_path(rel_path, protected_paths)

        if base_item is not None and cand_item is None:
            if protected:
                protected_violations.add(rel_path)
                protected_changes.append({"path": rel_path, "change": "deleted"})
                final_sources[rel_path] = base_item
            elif not is_allowed_path(rel_path, allowed_paths, protected_paths):
                final_sources[rel_path] = base_item
            continue

        if base_item is None and cand_item is not None:
            if protected:
                protected_violations.add(rel_path)
                protected_changes.append({"path": rel_path, "change": "added"})
            elif is_allowed_path(rel_path, allowed_paths, protected_paths):
                final_sources[rel_path] = cand_item
            continue

        assert base_item is not None and cand_item is not None
        changed = (base_item[1].sha256 != cand_item[1].sha256) or (
            base_item[1].mode != cand_item[1].mode
        )
        if not changed:
            final_sources[rel_path] = base_item
        elif protected:
            protected_violations.add(rel_path)
            protected_changes.append({"path": rel_path, "change": "modified"})
            final_sources[rel_path] = base_item
        elif is_allowed_path(rel_path, allowed_paths, protected_paths):
            final_sources[rel_path] = cand_item
        else:
            final_sources[rel_path] = base_item

    total_bytes = sum(item[1].size for item in final_sources.values())
    if total_bytes > max_total_bytes:
        raise CleanRoomSecurityError(
            f"Clean-room total size ({total_bytes}) exceeds max_total_bytes={max_total_bytes}",
            code="limit_exceeded",
        )

    clean_room_dir.mkdir(parents=True, exist_ok=True)
    final_entries: list[SnapshotEntry] = []
    for rel_path in sorted(final_sources):
        src_path, entry = final_sources[rel_path]
        dst = clean_room_dir / rel_path
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_path, dst)
        final_entries.append(entry)

    protected_changes.sort(key=lambda item: (item["path"], item["change"]))
    protected_changes_digest = sha256_canonical(protected_changes)
    assembled_manifest_digest = _manifest_digest(final_entries)
    input_digest = sha256_canonical(
        {
            "assembled_manifest_digest": assembled_manifest_digest,
            "base_manifest_digest": base_manifest_digest,
            "protected_changes_digest": protected_changes_digest,
        }
    )

    return CleanRoomBuildResult(
        clean_room_dir=clean_room_dir,
        base_manifest_digest=base_manifest_digest,
        protected_changes_digest=protected_changes_digest,
        input_digest=input_digest,
        protected_path_violations=tuple(sorted(protected_violations)),
        manifest=tuple(final_entries),
        provenance=provenance,
    )


def manifest_to_dicts(entries: Sequence[SnapshotEntry]) -> list[dict[str, Any]]:
    return [
        {"path": e.path, "mode": e.mode, "size": e.size, "sha256": e.sha256}
        for e in sorted(entries, key=lambda item: item.path)
    ]


__all__ = [
    "CleanRoomBuildResult",
    "CleanRoomSecurityError",
    "build_clean_room_from_dirs",
    "build_clean_room_from_snapshot",
    "manifest_to_dicts",
]
