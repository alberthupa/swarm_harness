"""Filesystem-backed GenomeStorePort with isolated RLIMIT subprocess certification (M14, ADR 0026).

Stores content-addressed 6-layer `SwarmGenome` bundles under `$SWARMH_LEARNING_HOME/genomes/<dir>/`:
- Verifies SHA-256 of every Option-B overlay file before writing AND again before loading.
- Certifies every Python plugin overlay in a scrubbed-env, networkless, CPU/RSS-limited subprocess
  (`sandbox_runner.py`) with a hard wall timeout (`5.0s` default) running AST validation +
  `PluginConformanceKit` + `assert_plugin_effects_pure`.
- Exposes certified plugins under their registered plugin IDs (`<plugin_id>` / `genome_<sha16>`
  naming) via `load_certified_plugins(genome_id)`.

Leaf adapter importing strictly `swarmh.core.domain` + stdlib.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from swarmh.adapters.genome_store.sandbox_runner import _load_plugin_from_file
from swarmh.core.domain import (
    GenomeCertificationReport,
    OverlayCertificationItem,
    PluginInterface,
    PluginOverlaySpec,
    SwarmGenome,
    validate_plugin_source,
)

DEFAULT_SANDBOX_TIMEOUT_S = 5.0
DEFAULT_SANDBOX_CPU_S = 5
DEFAULT_SANDBOX_MEMORY_MB = 256
_SAFE_DIR_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def _genome_dir_name(genome_id: str) -> str:
    return _SAFE_DIR_RE.sub("_", genome_id.strip())


def _safe_child_path(base: Path, rel_path: str) -> Path:
    resolved_base = base.resolve()
    target = (resolved_base / rel_path).resolve()
    try:
        target.relative_to(resolved_base)
    except ValueError as exc:
        msg = f"overlay rel_path escapes genome directory: '{rel_path}'"
        raise ValueError(msg) from exc
    return target


def _swarmh_src_root() -> str:
    # File is at <src>/swarmh/adapters/genome_store/store.py -> parents[3] is <src>.
    return str(Path(__file__).resolve().parents[3])


class _RegisteredIdPluginProxy:
    """Thin proxy ensuring a loaded overlay plugin exposes its certified overlay `plugin_id`."""

    def __init__(self, inner: PluginInterface, registered_id: str) -> None:
        self._inner = inner
        self._registered_id = registered_id

    @property
    def id(self) -> str:
        return self._registered_id

    @property
    def version(self) -> str:
        return self._inner.version

    @property
    def kind(self) -> Any:
        return self._inner.kind

    @property
    def config_schema(self) -> Mapping[str, Any]:
        return self._inner.config_schema

    def on_activate(self, ctx: Any, config: Mapping[str, Any]) -> Any:
        return self._inner.on_activate(ctx, config)

    def on_event(self, ctx: Any, event: Any) -> Any:
        return self._inner.on_event(ctx, event)

    def on_deactivate(self, ctx: Any) -> Any:
        return self._inner.on_deactivate(ctx)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp_", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def write_candidate_genome_files(
    dest_dir: Path | str,
    genome_payload: Mapping[str, Any],
    overlay_sources: Mapping[str, str] | None = None,
) -> Path:
    """Write a candidate `genome.json` and optional overlay files into a workspace tree."""
    root = Path(dest_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    genome_path = root / "genome.json"
    _atomic_write_bytes(
        genome_path,
        (json.dumps(dict(genome_payload), indent=2, sort_keys=True) + "\n").encode("utf-8"),
        mode=0o644,
    )
    for rel_path, source in sorted((overlay_sources or {}).items()):
        target = _safe_child_path(root, rel_path)
        _atomic_write_bytes(target, source.encode("utf-8"), mode=0o644)
    return genome_path


class FileGenomeStoreAdapter:
    """Filesystem `GenomeStorePort` storing bundles under `<learning_home>/genomes/`."""

    def __init__(
        self,
        root_dir: Path | str,
        *,
        sandbox_timeout_s: float = DEFAULT_SANDBOX_TIMEOUT_S,
        sandbox_cpu_s: int = DEFAULT_SANDBOX_CPU_S,
        sandbox_memory_mb: int = DEFAULT_SANDBOX_MEMORY_MB,
    ) -> None:
        self._root = Path(root_dir).resolve()
        self._sandbox_timeout_s = max(0.5, float(sandbox_timeout_s))
        self._sandbox_cpu_s = max(1, int(sandbox_cpu_s))
        self._sandbox_memory_mb = max(64, int(sandbox_memory_mb))

    @property
    def root_dir(self) -> Path:
        return self._root

    def _bundle_dir(self, genome_id: str) -> Path:
        return self._root / _genome_dir_name(genome_id)

    def _certify_single_plugin(
        self,
        spec: PluginOverlaySpec,
        file_path: Path,
    ) -> OverlayCertificationItem:
        t0 = time.monotonic()
        if not file_path.is_file():
            return OverlayCertificationItem(
                overlay_id=spec.plugin_id,
                kind=spec.kind,
                rel_path=spec.rel_path,
                sha256=spec.sha256,
                certified=False,
                error=f"missing overlay file '{spec.rel_path}'",
                duration_ms=int((time.monotonic() - t0) * 1000),
            )
        raw = file_path.read_bytes()
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != spec.sha256:
            return OverlayCertificationItem(
                overlay_id=spec.plugin_id,
                kind=spec.kind,
                rel_path=spec.rel_path,
                sha256=actual_sha,
                certified=False,
                error=f"sha256 mismatch: expected {spec.sha256}, got {actual_sha}",
                duration_ms=int((time.monotonic() - t0) * 1000),
            )
        # Fast in-process AST check before launching subprocess.
        try:
            validate_plugin_source(raw.decode("utf-8"))
        except Exception as exc:
            return OverlayCertificationItem(
                overlay_id=spec.plugin_id,
                kind=spec.kind,
                rel_path=spec.rel_path,
                sha256=actual_sha,
                certified=False,
                error=f"{type(exc).__name__}: {exc}",
                duration_ms=int((time.monotonic() - t0) * 1000),
            )

        # Scrubbed environment: ONLY PYTHONPATH pointing at swarmh src tree + minimal locale.
        scrubbed_env = {
            "PYTHONPATH": _swarmh_src_root(),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        }
        runner_path = str(Path(__file__).resolve().parent / "sandbox_runner.py")
        cmd = [
            sys.executable,
            "-S",
            runner_path,
            str(file_path),
            spec.sha256,
            spec.kind,
            str(self._sandbox_cpu_s),
            str(self._sandbox_memory_mb),
        ]
        # Note: `-S` skips site imports while preserving PYTHONPATH; wait—Python `-S` ignores
        # PYTHONPATH unless we use `-E`? Actually `-I` ignores PYTHONPATH! Plain `-s` ignores user
        # site-packages while honoring scrubbed `PYTHONPATH` cleanly.
        cmd[1] = "-s"

        try:
            proc = subprocess.run(
                cmd,
                env=scrubbed_env,
                cwd=str(file_path.parent),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=self._sandbox_timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return OverlayCertificationItem(
                overlay_id=spec.plugin_id,
                kind=spec.kind,
                rel_path=spec.rel_path,
                sha256=actual_sha,
                certified=False,
                error=f"sandbox timeout exceeded ({self._sandbox_timeout_s:.1f}s)",
                duration_ms=int((time.monotonic() - t0) * 1000),
            )

        duration_ms = int((time.monotonic() - t0) * 1000)
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        payload: dict[str, Any] = {}
        if stdout:
            try:
                parsed = json.loads(stdout.splitlines()[-1])
                if isinstance(parsed, dict):
                    payload = parsed
            except json.JSONDecodeError:
                payload = {}

        if proc.returncode == 0 and payload.get("certified") is True:
            return OverlayCertificationItem(
                overlay_id=spec.plugin_id,
                kind=spec.kind,
                rel_path=spec.rel_path,
                sha256=actual_sha,
                certified=True,
                registered_id=f"{spec.kind}:{spec.plugin_id}",
                duration_ms=duration_ms,
            )

        err = str(payload.get("error") or stderr or f"sandbox exited with code {proc.returncode}")
        return OverlayCertificationItem(
            overlay_id=spec.plugin_id,
            kind=spec.kind,
            rel_path=spec.rel_path,
            sha256=actual_sha,
            certified=False,
            error=err,
            duration_ms=duration_ms,
        )

    def certify_overlays(
        self,
        genome: SwarmGenome,
        *,
        overlay_files: Mapping[str, bytes] | None = None,
    ) -> GenomeCertificationReport:
        """Certify every overlay in `genome` via SHA-256 + AST + isolated RLIMIT subprocess."""
        items: list[OverlayCertificationItem] = []

        if overlay_files is not None:
            with tempfile.TemporaryDirectory(prefix="swarmh-genome-cert-") as tmp_dir:
                stage = Path(tmp_dir)
                for rel_path, content in overlay_files.items():
                    target = _safe_child_path(stage, rel_path)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
                for plugin_spec in genome.code_overlays.plugins:
                    target = _safe_child_path(stage, plugin_spec.rel_path)
                    items.append(self._certify_single_plugin(plugin_spec, target))
                for pack_spec in genome.code_overlays.packs:
                    target = _safe_child_path(stage, pack_spec.rel_path)
                    items.append(self._certify_pack_overlay(pack_spec, target))
        else:
            bdir = self._bundle_dir(genome.genome_id)
            for plugin_spec in genome.code_overlays.plugins:
                target = _safe_child_path(bdir, plugin_spec.rel_path)
                items.append(self._certify_single_plugin(plugin_spec, target))
            for pack_spec in genome.code_overlays.packs:
                target = _safe_child_path(bdir, pack_spec.rel_path)
                items.append(self._certify_pack_overlay(pack_spec, target))

        all_ok = all(item.certified for item in items)
        first_err = next((item.error for item in items if not item.certified), None)
        return GenomeCertificationReport(
            genome_id=genome.genome_id,
            certified=all_ok,
            items=tuple(items),
            error=first_err,
        )

    def _certify_pack_overlay(self, spec: Any, file_path: Path) -> OverlayCertificationItem:
        if not file_path.is_file():
            return OverlayCertificationItem(
                overlay_id=spec.pack_id,
                kind="pack",
                rel_path=spec.rel_path,
                sha256=spec.sha256,
                certified=False,
                error=f"missing pack overlay file '{spec.rel_path}'",
            )
        raw = file_path.read_bytes()
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != spec.sha256:
            return OverlayCertificationItem(
                overlay_id=spec.pack_id,
                kind="pack",
                rel_path=spec.rel_path,
                sha256=actual_sha,
                certified=False,
                error=f"sha256 mismatch: expected {spec.sha256}, got {actual_sha}",
            )
        return OverlayCertificationItem(
            overlay_id=spec.pack_id,
            kind="pack",
            rel_path=spec.rel_path,
            sha256=actual_sha,
            certified=True,
            registered_id=f"pack:{spec.pack_id}",
        )

    def save(
        self,
        genome: SwarmGenome,
        *,
        overlay_files: Mapping[str, bytes] | None = None,
    ) -> GenomeCertificationReport:
        """Certify overlays and atomically persist the genome bundle under `<root>/<genome_id>/`."""
        files_map = dict(overlay_files or {})
        report = self.certify_overlays(genome, overlay_files=files_map)
        if not report.certified:
            return report

        self._root.mkdir(parents=True, exist_ok=True)
        bdir = self._bundle_dir(genome.genome_id)
        bdir.mkdir(parents=True, exist_ok=True)
        try:
            for plugin_spec in genome.code_overlays.plugins:
                target = _safe_child_path(bdir, plugin_spec.rel_path)
                _atomic_write_bytes(target, files_map[plugin_spec.rel_path], mode=0o600)
            for pack_spec in genome.code_overlays.packs:
                target = _safe_child_path(bdir, pack_spec.rel_path)
                _atomic_write_bytes(target, files_map[pack_spec.rel_path], mode=0o600)
            _atomic_write_bytes(
                bdir / "genome.json",
                (genome.to_json() + "\n").encode("utf-8"),
                mode=0o600,
            )
            _atomic_write_bytes(
                bdir / "certification.json",
                (json.dumps(report.to_dict(), sort_keys=True, indent=2) + "\n").encode("utf-8"),
                mode=0o600,
            )
        except Exception:
            if not (bdir / "genome.json").is_file():
                shutil.rmtree(bdir, ignore_errors=True)
            raise
        return report

    def get(self, genome_id: str) -> SwarmGenome | None:
        manifest = self._bundle_dir(genome_id) / "genome.json"
        if not manifest.is_file():
            return None
        data = json.loads(manifest.read_text(encoding="utf-8"))
        return SwarmGenome.from_dict(data)

    def list_genomes(self) -> tuple[SwarmGenome, ...]:
        if not self._root.is_dir():
            return ()
        out: list[SwarmGenome] = []
        for entry in sorted(self._root.iterdir()):
            manifest = entry / "genome.json"
            if manifest.is_file():
                data = json.loads(manifest.read_text(encoding="utf-8"))
                out.append(SwarmGenome.from_dict(data))
        return tuple(out)

    def load_certified_plugins(self, genome_id: str) -> tuple[PluginInterface, ...]:
        """Re-verify SHA-256 + AST + certification manifest, then instantiate certified plugins."""
        bdir = self._bundle_dir(genome_id)
        manifest_path = bdir / "genome.json"
        cert_path = bdir / "certification.json"
        if not manifest_path.is_file() or not cert_path.is_file():
            msg = f"genome '{genome_id}' is not certified in store '{self._root}'"
            raise ValueError(msg)

        cert_data = json.loads(cert_path.read_text(encoding="utf-8"))
        if cert_data.get("certified") is not True:
            msg = f"genome '{genome_id}' certification status is not True"
            raise ValueError(msg)

        genome = SwarmGenome.from_dict(json.loads(manifest_path.read_text(encoding="utf-8")))
        loaded: list[PluginInterface] = []
        for spec in genome.code_overlays.plugins:
            target = _safe_child_path(bdir, spec.rel_path)
            if not target.is_file():
                msg = f"certified overlay missing on disk: '{spec.rel_path}'"
                raise ValueError(msg)
            raw = target.read_bytes()
            actual_sha = hashlib.sha256(raw).hexdigest()
            if actual_sha != spec.sha256:
                msg = (
                    f"certified overlay '{spec.plugin_id}' tampered on disk: "
                    f"expected {spec.sha256}, got {actual_sha}"
                )
                raise ValueError(msg)
            validate_plugin_source(raw.decode("utf-8"))
            plugin = _load_plugin_from_file(target, spec.kind)
            if plugin.id != spec.plugin_id:
                plugin = _RegisteredIdPluginProxy(plugin, spec.plugin_id)
            loaded.append(plugin)
        return tuple(loaded)


__all__ = [
    "DEFAULT_SANDBOX_CPU_S",
    "DEFAULT_SANDBOX_MEMORY_MB",
    "DEFAULT_SANDBOX_TIMEOUT_S",
    "FileGenomeStoreAdapter",
]
