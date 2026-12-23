"""Data-driven tool packs (`pack.yaml`) across three resolution roots (BACKLOG-1 §A, §F, §G.5).

Lives in `adapters/surface/` so filesystem reads/writes, `shutil`, `subprocess` (git clone), and
YAML loading stay strictly inside adapters per `.importlinter` and `test_architecture_guards.py`.

Resolution precedence (highest first):
1. Inline run config (`tools: { <id>: {...} }`)
2. State dir (`$SWARMH_STATE_DIR/packs/<id>/pack.yaml`)
3. Bundled wheel assets (`src/swarmh/assets/packs/<id>/pack.yaml`)
Plus optional `[project.entry-points."swarmh.tool_packs"]` escape hatch.
"""

from __future__ import annotations

import importlib.metadata
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from swarmh.core.domain import (
    AgentIdentity,
    AgentSurface,
    GuidanceDoc,
    McpServerSpec,
    PackRecord,
)

ENTRY_POINT_GROUP = "swarmh.tool_packs"
BUILTIN_PARTICIPANT_PACK = "participant"
BUILTIN_FRONT_PACK = "front_concierge"
_SAFE_PACK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class PackError(Exception):
    """Raised when a pack manifest is malformed or cannot be installed."""


@dataclass(frozen=True, slots=True)
class LoadedPack:
    pack_id: str
    version: str
    description: str
    source: str
    manifest: Mapping[str, Any]
    base_dir: Path | None = None


def _bundled_packs_dir() -> Path | None:
    try:
        ref = resources.files("swarmh").joinpath("assets", "packs")
        path = Path(str(ref))
        if path.is_dir():
            return path
    except Exception:
        pass
    local = Path(__file__).resolve().parents[2] / "assets" / "packs"
    return local if local.is_dir() else None


def _validate_pack_id(pack_id: str) -> str:
    cleaned = pack_id.strip()
    if not _SAFE_PACK_ID_RE.match(cleaned):
        msg = f"invalid pack id '{pack_id}'"
        raise PackError(msg)
    return cleaned


def _load_manifest_from_dir(pack_dir: Path, source: str) -> LoadedPack:
    manifest_path = pack_dir / "pack.yaml"
    if not manifest_path.is_file():
        msg = f"pack directory '{pack_dir}' is missing pack.yaml"
        raise PackError(msg)
    raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        msg = f"pack manifest '{manifest_path}' must be a YAML mapping"
        raise PackError(msg)
    pack_id = _validate_pack_id(str(raw.get("id") or pack_dir.name))
    return LoadedPack(
        pack_id=pack_id,
        version=str(raw.get("version", "1")),
        description=str(raw.get("description", "")),
        source=source,
        manifest=dict(raw),
        base_dir=pack_dir,
    )


def _resolve_env_value(
    raw: Any,
    *,
    env_lookup: Mapping[str, str],
    base_dir: Path | None,
) -> str | None:
    if isinstance(raw, Mapping):
        if "from_env" in raw:
            var = str(raw["from_env"])
            return env_lookup.get(var)
        if "from_file" in raw:
            fpath = Path(str(raw["from_file"]))
            if not fpath.is_absolute() and base_dir is not None:
                fpath = base_dir / fpath
            if not fpath.is_file():
                return None
            return fpath.read_text(encoding="utf-8").strip()
        msg = f"unsupported env reference object: {sorted(raw.keys())}"
        raise PackError(msg)
    return str(raw)


def _discover_entry_point_packs() -> dict[str, LoadedPack]:
    out: dict[str, LoadedPack] = {}
    try:
        eps = importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
    except Exception:
        return out
    for ep in eps:
        try:
            loaded = ep.load()
            raw = loaded() if callable(loaded) else loaded
            if not isinstance(raw, Mapping):
                continue
            pack_id = _validate_pack_id(str(raw.get("id") or ep.name))
            out[pack_id] = LoadedPack(
                pack_id=pack_id,
                version=str(raw.get("version", "1")),
                description=str(raw.get("description", "")),
                source=f"entry_point:{ep.name}",
                manifest=dict(raw),
                base_dir=None,
            )
        except Exception:
            continue
    return out


class PackStore:
    """Resolves, installs, and materializes tool packs into `AgentSurface`s."""

    def __init__(
        self,
        state_dir: Path | str,
        *,
        bundled_dir: Path | None = None,
    ) -> None:
        self.state_dir = Path(state_dir).resolve()
        self.packs_dir = self.state_dir / "packs"
        self._bundled_dir = bundled_dir if bundled_dir is not None else _bundled_packs_dir()

    def _discover_by_root(
        self, inline_tools: Mapping[str, Any] | None = None
    ) -> dict[str, LoadedPack]:
        packs: dict[str, LoadedPack] = {}

        # Lowest precedence: entry points, then bundled wheel assets
        packs.update(_discover_entry_point_packs())
        if self._bundled_dir is not None and self._bundled_dir.is_dir():
            for child in sorted(self._bundled_dir.iterdir()):
                if child.is_dir() and (child / "pack.yaml").is_file():
                    lp = _load_manifest_from_dir(child, "bundled")
                    packs[lp.pack_id] = lp

        # Middle precedence: $SWARMH_STATE_DIR/packs/<id>/pack.yaml
        if self.packs_dir.is_dir():
            for child in sorted(self.packs_dir.iterdir()):
                if child.is_dir() and (child / "pack.yaml").is_file():
                    lp = _load_manifest_from_dir(child, "state_dir")
                    packs[lp.pack_id] = lp

        # Highest precedence: inline `tools:` block from run config
        if isinstance(inline_tools, Mapping):
            for key, spec in sorted(inline_tools.items()):
                if not isinstance(spec, Mapping):
                    continue
                pack_id = _validate_pack_id(str(spec.get("id") or key))
                merged = dict(spec)
                merged.setdefault("id", pack_id)
                packs[pack_id] = LoadedPack(
                    pack_id=pack_id,
                    version=str(merged.get("version", "inline")),
                    description=str(merged.get("description", "")),
                    source="run_config",
                    manifest=merged,
                    base_dir=None,
                )

        return packs

    def list_packs(
        self,
        *,
        inline_tools: Mapping[str, Any] | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        env_lookup = os.environ if environ is None else environ
        packs = self._discover_by_root(inline_tools)
        rows: list[dict[str, Any]] = []
        for pack_id, lp in sorted(packs.items()):
            raw_req = lp.manifest.get("requires")
            req_env = (
                [str(v) for v in raw_req.get("env", ())]
                if isinstance(raw_req, Mapping) and isinstance(raw_req.get("env"), (list, tuple))
                else []
            )
            missing_env = [v for v in req_env if not env_lookup.get(v)]
            raw_servers = lp.manifest.get("mcp_servers")
            server_names = (
                sorted(str(k) for k in raw_servers) if isinstance(raw_servers, Mapping) else []
            )
            rows.append(
                {
                    "id": pack_id,
                    "version": lp.version,
                    "source": lp.source,
                    "description": lp.description,
                    "mcp_servers": server_names,
                    "requires_env": req_env,
                    "missing_env": missing_env,
                    "ready": not missing_env,
                }
            )
        return rows

    def add_pack(self, source: str, *, pack_id: str | None = None) -> dict[str, Any]:
        """Install a pack from a local directory or git URL into `$SWARMH_STATE_DIR/packs/`."""
        src = source.strip()
        if not src:
            raise PackError("pack source path or git URL is required")

        local_path = Path(src).expanduser()
        temp_dir: Path | None = None
        try:
            if local_path.is_dir():
                src_dir = local_path.resolve()
            elif src.startswith(("https://", "http://", "ssh://", "git@", "file://")):
                temp_dir = Path(tempfile.mkdtemp(prefix="swarmh-pack-"))
                proc = subprocess.run(
                    ["git", "clone", "--depth", "1", src, str(temp_dir / "repo")],
                    capture_output=True,
                    text=True,
                    timeout=60.0,
                    check=False,
                )
                if proc.returncode != 0:
                    msg = f"git clone failed for '{src}': {(proc.stderr or proc.stdout).strip()}"
                    raise PackError(msg)
                src_dir = temp_dir / "repo"
            else:
                msg = f"pack source '{src}' is neither an existing directory nor a git URL"
                raise PackError(msg)

            loaded = _load_manifest_from_dir(src_dir, "state_dir")
            target_id = _validate_pack_id(pack_id or loaded.pack_id)
            dest = self.packs_dir / target_id
            self.packs_dir.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(src_dir, dest, ignore=shutil.ignore_patterns(".git"))
            installed = _load_manifest_from_dir(dest, "state_dir")
            return {
                "id": target_id,
                "version": installed.version,
                "source": "state_dir",
                "path": str(dest),
                "description": installed.description,
            }
        finally:
            if temp_dir is not None and temp_dir.exists():
                shutil.rmtree(temp_dir, ignore_errors=True)

    def build_surface(
        self,
        *,
        run_id: str,
        agent_id: str,
        peers: Sequence[str],
        cwd: str | None,
        task: str | None,
        inline_tools: Mapping[str, Any] | None = None,
        pack_ids: Sequence[str] | None = None,
        environ: Mapping[str, str] | None = None,
        include_default_participant: bool = True,
        surface_dir: str | None = None,
    ) -> tuple[AgentSurface, tuple[str, ...]]:
        """Resolve packs and build the harness-neutral `AgentSurface` for one agent spawn."""
        env_lookup = os.environ if environ is None else environ
        discovered = self._discover_by_root(inline_tools)
        selected_ids: list[str] = []
        if include_default_participant and BUILTIN_PARTICIPANT_PACK in discovered:
            selected_ids.append(BUILTIN_PARTICIPANT_PACK)
        if pack_ids is not None:
            for pid in pack_ids:
                if pid not in selected_ids:
                    selected_ids.append(pid)
        elif include_default_participant:
            # Include any state_dir or inline run_config packs automatically.
            for pid, lp in sorted(discovered.items()):
                if lp.source in {"state_dir", "run_config"} and pid not in selected_ids:
                    selected_ids.append(pid)

        servers: dict[str, McpServerSpec] = {}
        guidance: list[GuidanceDoc] = []
        records: list[PackRecord] = []
        warnings: list[str] = []

        for pid in selected_ids:
            pack = discovered.get(pid)
            if pack is None:
                warnings.append(f"pack '{pid}' not found; skipped")
                continue

            raw_req = pack.manifest.get("requires")
            req_env = (
                [str(v) for v in raw_req.get("env", ())]
                if isinstance(raw_req, Mapping) and isinstance(raw_req.get("env"), (list, tuple))
                else []
            )
            missing = [v for v in req_env if not env_lookup.get(v)]
            if missing:
                warnings.append(f"pack '{pid}' skipped: missing required env {', '.join(missing)}")
                continue

            pack_commands: list[str] = []
            pack_env_keys: list[str] = []

            raw_servers = pack.manifest.get("mcp_servers")
            if isinstance(raw_servers, Mapping):
                for sname, sraw in sorted(raw_servers.items()):
                    if not isinstance(sraw, Mapping):
                        continue
                    resolved_env: dict[str, str] = {}
                    raw_env = sraw.get("env")
                    if isinstance(raw_env, Mapping):
                        for ek, ev in raw_env.items():
                            val = _resolve_env_value(
                                ev, env_lookup=env_lookup, base_dir=pack.base_dir
                            )
                            if val is not None:
                                resolved_env[str(ek)] = val
                                pack_env_keys.append(str(ek))
                    raw_env_vars = sraw.get("env_vars")
                    env_vars = (
                        tuple(str(v) for v in raw_env_vars)
                        if isinstance(raw_env_vars, (list, tuple))
                        else ()
                    )
                    pack_env_keys.extend(env_vars)
                    raw_args = sraw.get("args")
                    args = (
                        tuple(str(a) for a in raw_args)
                        if isinstance(raw_args, (list, tuple))
                        else ()
                    )
                    cmd = str(sraw["command"]) if sraw.get("command") is not None else None
                    url = str(sraw["url"]) if sraw.get("url") is not None else None
                    raw_headers = sraw.get("headers")
                    headers: dict[str, str] = {}
                    if isinstance(raw_headers, Mapping):
                        for hk, hv in raw_headers.items():
                            hval = _resolve_env_value(
                                hv, env_lookup=env_lookup, base_dir=pack.base_dir
                            )
                            if hval is not None:
                                headers[str(hk)] = hval
                    if cmd:
                        pack_commands.append(cmd)
                    approval_mode = (
                        str(sraw["approval_mode"]).strip()
                        if sraw.get("approval_mode") is not None
                        and str(sraw["approval_mode"]).strip()
                        else None
                    )
                    servers[str(sname)] = McpServerSpec(
                        name=str(sname),
                        command=cmd,
                        args=args,
                        env=resolved_env,
                        env_vars=env_vars,
                        url=url,
                        headers=headers,
                        approval_mode=approval_mode,
                        pack_id=pack.pack_id,
                        pack_version=pack.version,
                    )

            raw_guidance = pack.manifest.get("guidance")
            if isinstance(raw_guidance, (list, tuple)):
                for idx, entry in enumerate(raw_guidance):
                    if isinstance(entry, Mapping):
                        if "file" in entry and pack.base_dir is not None:
                            gpath = pack.base_dir / str(entry["file"])
                            if gpath.is_file():
                                guidance.append(
                                    GuidanceDoc(
                                        id=f"{pack.pack_id}:{idx}",
                                        title=str(entry.get("title") or pack.pack_id),
                                        content=gpath.read_text(encoding="utf-8"),
                                        source=pack.source,
                                    )
                                )
                        elif "text" in entry:
                            guidance.append(
                                GuidanceDoc(
                                    id=f"{pack.pack_id}:{idx}",
                                    title=str(entry.get("title") or pack.pack_id),
                                    content=str(entry["text"]),
                                    source=pack.source,
                                )
                            )
                    elif isinstance(entry, str) and entry.strip():
                        guidance.append(
                            GuidanceDoc(
                                id=f"{pack.pack_id}:{idx}",
                                title=pack.pack_id,
                                content=entry,
                                source=pack.source,
                            )
                        )

            records.append(
                PackRecord(
                    pack_id=pack.pack_id,
                    version=pack.version,
                    source=pack.source,
                    commands=tuple(pack_commands),
                    env_keys=tuple(pack_env_keys),
                )
            )

        resolved_surface_dir = (
            surface_dir
            if surface_dir is not None
            else str(self.state_dir / "runs" / run_id / "agents" / agent_id / "surface")
        )
        surface = AgentSurface(
            servers=servers,
            guidance=tuple(guidance),
            identity=AgentIdentity(
                run_id=run_id,
                agent_id=agent_id,
                peers=tuple(peers),
                cwd=cwd,
            ),
            task=task,
            surface_dir=resolved_surface_dir,
            packs=tuple(records),
        )
        return surface, tuple(warnings)


__all__ = [
    "BUILTIN_FRONT_PACK",
    "BUILTIN_PARTICIPANT_PACK",
    "ENTRY_POINT_GROUP",
    "LoadedPack",
    "PackError",
    "PackStore",
]
