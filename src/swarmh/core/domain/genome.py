"""Pure domain contract for the 6-layer content-addressed SwarmGenome (M14, ADR 0026).

Encodes every RSI-evolvable dimension of a Swarm Harness run into one canonical, immutable,
content-addressed blueprint (`genome:<sha256[:16]>`):

- Layer 1 (`1_trajectories`): opening `(topology, interaction, decision)` + context-conditioned
  multi-phase transitions (`on_phase_exit`, `on_stagnation`, etc.).
- Layer 2 (`2_roster`): `workspace_mode` (`shared` | `isolated_forest`) + multi-slot agent roster
  (`slot_id`, `role`, `harness`, `model`, `effort`, `permission_profile`, `fallbacks`).
- Layer 3 (`3_reflexes`): `control_policy`, `control_policy_config`, and per-run
  `diagnostic_configs`.
- Layer 4 (`4_surface`): `pack_ids`, subtractive `tool_denylist`, per-interaction
  `brief_overrides`, and `nudge_template`.
- Layer 5 (`5_intake_routing`): `category_cues` and bounded `exploration_rate`.
- Layer 6 (`6_early_pruning`): checkpoint cost/score pruning thresholds and `on_breach_action`.
- `code_overlays`: optional SHA-256-pinned Option-B pure Python plugin & pack overlays (never
  `PluginKind.EVALUATOR`).

Pure stdlib only; zero I/O, zero tech dependencies.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from swarmh.core.domain.plugins import PluginInterface, PluginKind

GENOME_SCHEMA_VERSION = 1
BUILTIN_DEFAULT_GENOME_ID = "genome:builtin_default_v1"
VALID_WORKSPACE_MODES: frozenset[str] = frozenset({"shared", "isolated_forest"})
VALID_ON_BREACH_ACTIONS: frozenset[str] = frozenset(
    {
        "pairing.replace_or_escalate",
        "pairing.replace",
        "candidate.withdraw",
        "escalate",
    }
)
ALLOWED_OVERLAY_PLUGIN_KINDS: frozenset[str] = frozenset(
    {
        PluginKind.TOPOLOGY.value,
        PluginKind.INTERACTION.value,
        PluginKind.DECISION.value,
        PluginKind.DIAGNOSTIC.value,
        PluginKind.CONTROL_POLICY.value,
    }
)
_ISOLATED_SAFE_INTERACTIONS: frozenset[str] = frozenset({"independent_exploration", "competition"})
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_GENOME_ID_RE = re.compile(r"^genome:[a-z0-9][a-z0-9_-]{2,63}$")
_PLUGIN_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{1,95}$")
MAX_GENOME_SLOTS = 16


class GenomeValidationError(ValueError):
    """Raised when a SwarmGenome violates schema, safety, or dimension compatibility rules."""


def _freeze_mapping(data: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if data is None:
        return MappingProxyType({})
    if isinstance(data, MappingProxyType):
        return data
    return MappingProxyType(copy.deepcopy(dict(data)))


def _freeze_str_mapping(data: Mapping[str, Any] | None) -> Mapping[str, str]:
    if not data:
        return MappingProxyType({})
    return MappingProxyType({str(k): str(v) for k, v in sorted(data.items())})


def _freeze_nested_mappings(
    data: Mapping[str, Mapping[str, Any]] | None,
) -> Mapping[str, Mapping[str, Any]]:
    if not data:
        return MappingProxyType({})
    return MappingProxyType(
        {str(k): _freeze_mapping(v) for k, v in sorted(data.items()) if isinstance(v, Mapping)}
    )


def _validate_rel_posix_path(rel_path: str) -> str:
    cleaned = rel_path.strip()
    if not cleaned:
        raise GenomeValidationError("overlay rel_path must be non-empty")
    if cleaned.startswith("/") or "\\" in cleaned:
        raise GenomeValidationError(f"overlay rel_path must be relative POSIX: '{cleaned}'")
    parts = cleaned.split("/")
    if any(p in {"", ".", ".."} for p in parts):
        raise GenomeValidationError(f"overlay rel_path contains unsafe segment: '{cleaned}'")
    return cleaned


def _validate_sha256(digest: str, label: str) -> str:
    low = digest.strip().lower()
    if not _SHA256_RE.match(low):
        raise GenomeValidationError(f"{label} sha256 must be 64 hex characters, got '{digest}'")
    return low


@dataclass(frozen=True, slots=True)
class PhaseSpec:
    """One `(topology, interaction, decision)` execution phase tuple."""

    topology: str
    interaction: str
    decision: str

    def __post_init__(self) -> None:
        for attr in ("topology", "interaction", "decision"):
            val = getattr(self, attr)
            if not isinstance(val, str) or not val.strip():
                raise GenomeValidationError(f"PhaseSpec.{attr} must be a non-empty string")
            object.__setattr__(self, attr, val.strip())

    @property
    def signature(self) -> str:
        return f"{self.topology}/{self.interaction}/{self.decision}"

    def to_dict(self) -> dict[str, str]:
        return {
            "topology": self.topology,
            "interaction": self.interaction,
            "decision": self.decision,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PhaseSpec:
        return cls(
            topology=str(data["topology"]),
            interaction=str(data["interaction"]),
            decision=str(data["decision"]),
        )


@dataclass(frozen=True, slots=True)
class TrajectoryLayer:
    """Layer 1: opening phase + context-conditioned multi-phase transitions."""

    opening: PhaseSpec
    transitions: Mapping[str, Mapping[str, PhaseSpec]] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def __post_init__(self) -> None:
        frozen_outer: dict[str, Mapping[str, PhaseSpec]] = {}
        for state_sig, triggers in sorted(self.transitions.items()):
            inner: dict[str, PhaseSpec] = {}
            for trig, target in sorted(triggers.items()):
                spec = target if isinstance(target, PhaseSpec) else PhaseSpec.from_dict(target)
                inner[str(trig).strip()] = spec
            frozen_outer[str(state_sig).strip()] = MappingProxyType(inner)
        object.__setattr__(self, "transitions", MappingProxyType(frozen_outer))

    def to_dict(self) -> dict[str, Any]:
        return {
            "opening": self.opening.to_dict(),
            "transitions": {
                sig: {trig: spec.to_dict() for trig, spec in sorted(triggers.items())}
                for sig, triggers in sorted(self.transitions.items())
            },
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TrajectoryLayer:
        raw_trans = data.get("transitions") or {}
        transitions: dict[str, dict[str, PhaseSpec]] = {}
        if isinstance(raw_trans, Mapping):
            for sig, triggers in raw_trans.items():
                if not isinstance(triggers, Mapping):
                    raise GenomeValidationError(f"transitions[{sig!r}] must be an object")
                transitions[str(sig)] = {
                    str(trig): PhaseSpec.from_dict(spec) for trig, spec in triggers.items()
                }
        return cls(
            opening=PhaseSpec.from_dict(data["opening"]),
            transitions=transitions,
        )


@dataclass(frozen=True, slots=True)
class FallbackPairingSpec:
    """One fallback `(harness, model, effort)` pairing for a roster slot."""

    harness: str
    model: str
    effort: str | None = None

    def __post_init__(self) -> None:
        if not self.harness.strip() or not self.model.strip():
            raise GenomeValidationError("FallbackPairingSpec requires non-empty harness and model")
        object.__setattr__(self, "harness", self.harness.strip())
        object.__setattr__(self, "model", self.model.strip())
        if self.effort is not None:
            eff = self.effort.strip()
            object.__setattr__(self, "effort", eff or None)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"harness": self.harness, "model": self.model}
        if self.effort is not None:
            out["effort"] = self.effort
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FallbackPairingSpec:
        return cls(
            harness=str(data["harness"]),
            model=str(data["model"]),
            effort=str(data["effort"]) if data.get("effort") is not None else None,
        )


@dataclass(frozen=True, slots=True)
class RosterSlotSpec:
    """One slot in Layer 2 (`2_roster.slots`)."""

    slot_id: str
    role: str
    harness: str
    model: str
    effort: str | None = None
    permission_profile: str = "auto_workspace"
    fallbacks: tuple[FallbackPairingSpec, ...] = ()

    def __post_init__(self) -> None:
        for attr in ("slot_id", "role", "harness", "model", "permission_profile"):
            val = getattr(self, attr)
            if not isinstance(val, str) or not val.strip():
                raise GenomeValidationError(f"RosterSlotSpec.{attr} must be non-empty")
            object.__setattr__(self, attr, val.strip())
        if self.effort is not None:
            eff = self.effort.strip()
            object.__setattr__(self, "effort", eff or None)
        fbs = tuple(
            fb if isinstance(fb, FallbackPairingSpec) else FallbackPairingSpec.from_dict(fb)
            for fb in self.fallbacks
        )
        object.__setattr__(self, "fallbacks", fbs)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "slot_id": self.slot_id,
            "role": self.role,
            "harness": self.harness,
            "model": self.model,
            "permission_profile": self.permission_profile,
            "fallbacks": [fb.to_dict() for fb in self.fallbacks],
        }
        if self.effort is not None:
            out["effort"] = self.effort
        return out

    def to_agent_spec(self) -> dict[str, Any]:
        """Materialize this slot into a `ConfigRevision.agents` / `agent.spawn` entry."""
        options: dict[str, Any] = {"permission_profile": self.permission_profile}
        if self.fallbacks:
            options["fallbacks"] = [fb.to_dict() for fb in self.fallbacks]
        entry: dict[str, Any] = {
            "agent_id": self.slot_id,
            "role": self.role,
            "harness": self.harness,
            "model": self.model,
            "options": options,
        }
        if self.effort is not None:
            entry["effort"] = self.effort
        if self.fallbacks:
            entry["fallbacks"] = [fb.to_dict() for fb in self.fallbacks]
        return entry

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RosterSlotSpec:
        raw_fbs = data.get("fallbacks") or ()
        return cls(
            slot_id=str(data["slot_id"]),
            role=str(data.get("role", "explorer")),
            harness=str(data["harness"]),
            model=str(data["model"]),
            effort=str(data["effort"]) if data.get("effort") is not None else None,
            permission_profile=str(data.get("permission_profile", "auto_workspace")),
            fallbacks=tuple(FallbackPairingSpec.from_dict(fb) for fb in raw_fbs),
        )


@dataclass(frozen=True, slots=True)
class RosterLayer:
    """Layer 2: workspace mode and multi-slot agent roster."""

    workspace_mode: str = "shared"
    slots: tuple[RosterSlotSpec, ...] = ()

    def __post_init__(self) -> None:
        wm = self.workspace_mode.strip()
        if wm not in VALID_WORKSPACE_MODES:
            raise GenomeValidationError(
                f"workspace_mode must be one of {sorted(VALID_WORKSPACE_MODES)}, got '{wm}'"
            )
        object.__setattr__(self, "workspace_mode", wm)
        slots = tuple(
            s if isinstance(s, RosterSlotSpec) else RosterSlotSpec.from_dict(s) for s in self.slots
        )
        if len(slots) > MAX_GENOME_SLOTS:
            raise GenomeValidationError(
                f"RosterLayer may declare at most {MAX_GENOME_SLOTS} slots, got {len(slots)}"
            )
        seen: set[str] = set()
        for slot in slots:
            if slot.slot_id in seen:
                raise GenomeValidationError(f"Duplicate slot_id '{slot.slot_id}' in RosterLayer")
            seen.add(slot.slot_id)
        object.__setattr__(self, "slots", slots)

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_mode": self.workspace_mode,
            "slots": [s.to_dict() for s in self.slots],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RosterLayer:
        return cls(
            workspace_mode=str(data.get("workspace_mode", "shared")),
            slots=tuple(RosterSlotSpec.from_dict(s) for s in data.get("slots", ())),
        )


@dataclass(frozen=True, slots=True)
class ReflexLayer:
    """Layer 3: control policy plugin + config + per-run diagnostic thresholds."""

    control_policy: str = "hybrid"
    control_policy_config: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    diagnostic_configs: Mapping[str, Mapping[str, Any]] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def __post_init__(self) -> None:
        cp = self.control_policy.strip()
        if not cp:
            raise GenomeValidationError("ReflexLayer.control_policy must be non-empty")
        object.__setattr__(self, "control_policy", cp)
        object.__setattr__(
            self, "control_policy_config", _freeze_mapping(self.control_policy_config)
        )
        object.__setattr__(
            self, "diagnostic_configs", _freeze_nested_mappings(self.diagnostic_configs)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "control_policy": self.control_policy,
            "control_policy_config": copy.deepcopy(dict(self.control_policy_config)),
            "diagnostic_configs": {
                k: copy.deepcopy(dict(v)) for k, v in sorted(self.diagnostic_configs.items())
            },
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReflexLayer:
        return cls(
            control_policy=str(data.get("control_policy", "hybrid")),
            control_policy_config=dict(data.get("control_policy_config") or {}),
            diagnostic_configs={
                str(k): dict(v)
                for k, v in (data.get("diagnostic_configs") or {}).items()
                if isinstance(v, Mapping)
            },
        )


@dataclass(frozen=True, slots=True)
class SurfaceLayer:
    """Layer 4: pack selection, subtractive tool denylist, brief overrides, and nudge template."""

    pack_ids: tuple[str, ...] = ("participant",)
    tool_denylist: tuple[str, ...] = ()
    brief_overrides: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    nudge_template: str | None = None

    def __post_init__(self) -> None:
        packs = tuple(dict.fromkeys(str(p).strip() for p in self.pack_ids if str(p).strip()))
        deny = tuple(sorted({str(t).strip() for t in self.tool_denylist if str(t).strip()}))
        object.__setattr__(self, "pack_ids", packs)
        object.__setattr__(self, "tool_denylist", deny)
        object.__setattr__(self, "brief_overrides", _freeze_str_mapping(self.brief_overrides))
        if self.nudge_template is not None:
            nt = self.nudge_template.strip()
            object.__setattr__(self, "nudge_template", nt or None)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "pack_ids": list(self.pack_ids),
            "tool_denylist": list(self.tool_denylist),
            "brief_overrides": dict(self.brief_overrides),
        }
        if self.nudge_template is not None:
            out["nudge_template"] = self.nudge_template
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SurfaceLayer:
        return cls(
            pack_ids=tuple(str(p) for p in data.get("pack_ids", ("participant",))),
            tool_denylist=tuple(str(t) for t in data.get("tool_denylist", ())),
            brief_overrides=dict(data.get("brief_overrides") or {}),
            nudge_template=(
                str(data["nudge_template"]) if data.get("nudge_template") is not None else None
            ),
        )


@dataclass(frozen=True, slots=True)
class IntakeRoutingLayer:
    """Layer 5: deterministic taxonomy category cues and bounded exploration rate."""

    category_cues: Mapping[str, tuple[str, ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    exploration_rate: float = 0.10

    def __post_init__(self) -> None:
        frozen_cues: dict[str, tuple[str, ...]] = {}
        for cat, words in sorted(self.category_cues.items()):
            cleaned_cat = str(cat).strip().lower()
            if not cleaned_cat:
                continue
            cleaned_words = tuple(
                dict.fromkeys(str(w).strip().lower() for w in words if str(w).strip())
            )
            if cleaned_words:
                frozen_cues[cleaned_cat] = cleaned_words
        object.__setattr__(self, "category_cues", MappingProxyType(frozen_cues))
        rate = float(self.exploration_rate)
        if not (0.0 <= rate <= 1.0):
            raise GenomeValidationError(
                f"IntakeRoutingLayer.exploration_rate must be in [0.0, 1.0], got {rate}"
            )
        object.__setattr__(self, "exploration_rate", rate)

    def to_dict(self) -> dict[str, Any]:
        return {
            "category_cues": {k: list(v) for k, v in sorted(self.category_cues.items())},
            "exploration_rate": self.exploration_rate,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> IntakeRoutingLayer:
        raw_cues = data.get("category_cues") or {}
        cues: dict[str, tuple[str, ...]] = {}
        if isinstance(raw_cues, Mapping):
            for k, v in raw_cues.items():
                if isinstance(v, (list, tuple)):
                    cues[str(k)] = tuple(str(x) for x in v)
        return cls(
            category_cues=cues,
            exploration_rate=float(data.get("exploration_rate", 0.10)),
        )


@dataclass(frozen=True, slots=True)
class EarlyPruningLayer:
    """Layer 6: checkpoint cost/score pruning thresholds and breach action."""

    max_cost_without_verified_lift_usd: float | None = None
    min_checkpoint_score_by_phase_2: float | None = None
    on_breach_action: str = "pairing.replace_or_escalate"

    def __post_init__(self) -> None:
        if self.max_cost_without_verified_lift_usd is not None:
            mc = float(self.max_cost_without_verified_lift_usd)
            if mc <= 0.0:
                raise GenomeValidationError("max_cost_without_verified_lift_usd must be > 0")
            object.__setattr__(self, "max_cost_without_verified_lift_usd", mc)
        if self.min_checkpoint_score_by_phase_2 is not None:
            ms = float(self.min_checkpoint_score_by_phase_2)
            if not (0.0 <= ms <= 1.0):
                raise GenomeValidationError("min_checkpoint_score_by_phase_2 must be in [0.0, 1.0]")
            object.__setattr__(self, "min_checkpoint_score_by_phase_2", ms)
        action = self.on_breach_action.strip()
        if action not in VALID_ON_BREACH_ACTIONS:
            raise GenomeValidationError(
                f"on_breach_action must be one of {sorted(VALID_ON_BREACH_ACTIONS)}, got '{action}'"
            )
        object.__setattr__(self, "on_breach_action", action)

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_cost_without_verified_lift_usd": self.max_cost_without_verified_lift_usd,
            "min_checkpoint_score_by_phase_2": self.min_checkpoint_score_by_phase_2,
            "on_breach_action": self.on_breach_action,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EarlyPruningLayer:
        mc = data.get("max_cost_without_verified_lift_usd")
        ms = data.get("min_checkpoint_score_by_phase_2")
        return cls(
            max_cost_without_verified_lift_usd=float(mc) if mc is not None else None,
            min_checkpoint_score_by_phase_2=float(ms) if ms is not None else None,
            on_breach_action=str(data.get("on_breach_action", "pairing.replace_or_escalate")),
        )


@dataclass(frozen=True, slots=True)
class GenomeLayers:
    """All 6 RSI-evolvable layers of a SwarmGenome."""

    trajectories: TrajectoryLayer
    roster: RosterLayer = field(default_factory=RosterLayer)
    reflexes: ReflexLayer = field(default_factory=ReflexLayer)
    surface: SurfaceLayer = field(default_factory=SurfaceLayer)
    intake_routing: IntakeRoutingLayer = field(default_factory=IntakeRoutingLayer)
    early_pruning: EarlyPruningLayer = field(default_factory=EarlyPruningLayer)

    def to_dict(self) -> dict[str, Any]:
        return {
            "1_trajectories": self.trajectories.to_dict(),
            "2_roster": self.roster.to_dict(),
            "3_reflexes": self.reflexes.to_dict(),
            "4_surface": self.surface.to_dict(),
            "5_intake_routing": self.intake_routing.to_dict(),
            "6_early_pruning": self.early_pruning.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GenomeLayers:
        return cls(
            trajectories=TrajectoryLayer.from_dict(data["1_trajectories"]),
            roster=RosterLayer.from_dict(data.get("2_roster") or {}),
            reflexes=ReflexLayer.from_dict(data.get("3_reflexes") or {}),
            surface=SurfaceLayer.from_dict(data.get("4_surface") or {}),
            intake_routing=IntakeRoutingLayer.from_dict(data.get("5_intake_routing") or {}),
            early_pruning=EarlyPruningLayer.from_dict(data.get("6_early_pruning") or {}),
        )


@dataclass(frozen=True, slots=True)
class PluginOverlaySpec:
    """Option-B sandboxed pure Python plugin overlay manifest entry."""

    plugin_id: str
    kind: str
    rel_path: str
    sha256: str

    def __post_init__(self) -> None:
        pid = self.plugin_id.strip()
        if not _PLUGIN_ID_RE.match(pid):
            raise GenomeValidationError(f"Invalid overlay plugin_id '{self.plugin_id}'")
        kind = self.kind.strip()
        if kind == PluginKind.EVALUATOR.value:
            raise GenomeValidationError("PluginKind.EVALUATOR is frozen outside RSI overlays")
        if kind not in ALLOWED_OVERLAY_PLUGIN_KINDS:
            raise GenomeValidationError(
                f"Overlay plugin kind must be one of {sorted(ALLOWED_OVERLAY_PLUGIN_KINDS)}, "
                f"got '{kind}'"
            )
        rel = _validate_rel_posix_path(self.rel_path)
        if not rel.endswith(".py"):
            raise GenomeValidationError(f"Plugin overlay rel_path must end in '.py': '{rel}'")
        digest = _validate_sha256(self.sha256, f"plugin overlay '{pid}'")
        object.__setattr__(self, "plugin_id", pid)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "rel_path", rel)
        object.__setattr__(self, "sha256", digest)

    def to_dict(self) -> dict[str, str]:
        return {
            "plugin_id": self.plugin_id,
            "kind": self.kind,
            "rel_path": self.rel_path,
            "sha256": self.sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PluginOverlaySpec:
        return cls(
            plugin_id=str(data["plugin_id"]),
            kind=str(data["kind"]),
            rel_path=str(data["rel_path"]),
            sha256=str(data["sha256"]),
        )


@dataclass(frozen=True, slots=True)
class PackOverlaySpec:
    """Option-B declarative pack overlay manifest entry."""

    pack_id: str
    rel_path: str
    sha256: str

    def __post_init__(self) -> None:
        pid = self.pack_id.strip()
        if not _PLUGIN_ID_RE.match(pid):
            raise GenomeValidationError(f"Invalid overlay pack_id '{self.pack_id}'")
        rel = _validate_rel_posix_path(self.rel_path)
        digest = _validate_sha256(self.sha256, f"pack overlay '{pid}'")
        object.__setattr__(self, "pack_id", pid)
        object.__setattr__(self, "rel_path", rel)
        object.__setattr__(self, "sha256", digest)

    def to_dict(self) -> dict[str, str]:
        return {
            "pack_id": self.pack_id,
            "rel_path": self.rel_path,
            "sha256": self.sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PackOverlaySpec:
        return cls(
            pack_id=str(data["pack_id"]),
            rel_path=str(data["rel_path"]),
            sha256=str(data["sha256"]),
        )


@dataclass(frozen=True, slots=True)
class CodeOverlays:
    """SHA-256-pinned Option-B plugin and pack overlays attached to a SwarmGenome."""

    plugins: tuple[PluginOverlaySpec, ...] = ()
    packs: tuple[PackOverlaySpec, ...] = ()

    def __post_init__(self) -> None:
        plugins = tuple(
            p if isinstance(p, PluginOverlaySpec) else PluginOverlaySpec.from_dict(p)
            for p in self.plugins
        )
        packs = tuple(
            p if isinstance(p, PackOverlaySpec) else PackOverlaySpec.from_dict(p)
            for p in self.packs
        )
        seen_plugins: set[tuple[str, str]] = set()
        for p in plugins:
            key = (p.kind, p.plugin_id)
            if key in seen_plugins:
                raise GenomeValidationError(f"Duplicate plugin overlay {p.kind}:{p.plugin_id}")
            seen_plugins.add(key)
        object.__setattr__(self, "plugins", plugins)
        object.__setattr__(self, "packs", packs)

    def to_dict(self) -> dict[str, Any]:
        return {
            "plugins": [p.to_dict() for p in self.plugins],
            "packs": [p.to_dict() for p in self.packs],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CodeOverlays:
        return cls(
            plugins=tuple(PluginOverlaySpec.from_dict(p) for p in data.get("plugins", ())),
            packs=tuple(PackOverlaySpec.from_dict(p) for p in data.get("packs", ())),
        )


@dataclass(frozen=True, slots=True)
class ProvenEnvironment:
    """Harness major.minor versions and models under which a genome was proven."""

    harnesses: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    models: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "harnesses", _freeze_str_mapping(self.harnesses))
        object.__setattr__(
            self,
            "models",
            tuple(sorted({str(m).strip() for m in self.models if str(m).strip()})),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "harnesses": dict(self.harnesses),
            "models": list(self.models),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProvenEnvironment:
        return cls(
            harnesses=dict(data.get("harnesses") or {}),
            models=tuple(str(m) for m in data.get("models", ())),
        )


def _canonical_body(
    *,
    schema_version: int,
    parent_genome_id: str | None,
    target_categories: Sequence[str],
    proven_environment: ProvenEnvironment,
    layers: GenomeLayers,
    code_overlays: CodeOverlays,
) -> dict[str, Any]:
    return {
        "schema_version": schema_version,
        "parent_genome_id": parent_genome_id,
        "target_categories": sorted(
            {str(c).strip().lower() for c in target_categories if str(c).strip()}
        ),
        "proven_environment": proven_environment.to_dict(),
        "layers": layers.to_dict(),
        "code_overlays": code_overlays.to_dict(),
    }


def compute_genome_id(
    *,
    schema_version: int = GENOME_SCHEMA_VERSION,
    parent_genome_id: str | None = None,
    target_categories: Sequence[str] = ("general",),
    proven_environment: ProvenEnvironment | None = None,
    layers: GenomeLayers,
    code_overlays: CodeOverlays | None = None,
) -> str:
    """Compute canonical content-addressed `genome:<sha256[:16]>` identifier."""
    body = _canonical_body(
        schema_version=schema_version,
        parent_genome_id=parent_genome_id,
        target_categories=target_categories,
        proven_environment=proven_environment or ProvenEnvironment(),
        layers=layers,
        code_overlays=code_overlays or CodeOverlays(),
    )
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"genome:{digest}"


def validate_genome_compatibility(genome: SwarmGenome) -> None:
    """Enforce cross-layer dimension compatibility invariants on a `SwarmGenome`."""
    overlay_interactions = {
        p.plugin_id for p in genome.code_overlays.plugins if p.kind == PluginKind.INTERACTION.value
    }

    def _check_phase(phase: PhaseSpec, context_label: str) -> None:
        if (
            phase.topology == "isolated"
            and phase.interaction not in _ISOLATED_SAFE_INTERACTIONS
            and phase.interaction not in overlay_interactions
        ):
            raise GenomeValidationError(
                f"{context_label}: topology 'isolated' is incompatible with interaction "
                f"'{phase.interaction}'"
            )
        if phase.interaction == "blackboard_collaboration" and phase.topology in {
            "isolated",
            "singleton",
        }:
            raise GenomeValidationError(
                f"{context_label}: interaction 'blackboard_collaboration' requires a shared "
                f"blackboard topology, not '{phase.topology}'"
            )
        if phase.topology == "singleton" and len(genome.layers.roster.slots) > 1:
            raise GenomeValidationError(
                f"{context_label}: topology 'singleton' permits at most 1 roster slot, got "
                f"{len(genome.layers.roster.slots)}"
            )

    _check_phase(genome.layers.trajectories.opening, "opening")
    for sig, triggers in genome.layers.trajectories.transitions.items():
        for trig, target in triggers.items():
            _check_phase(target, f"transition[{sig}].{trig}")


@dataclass(frozen=True, slots=True)
class SwarmGenome:
    """Immutable, content-addressed 6-layer RSI blueprint."""

    genome_id: str
    layers: GenomeLayers
    schema_version: int = GENOME_SCHEMA_VERSION
    parent_genome_id: str | None = None
    target_categories: tuple[str, ...] = ("general",)
    proven_environment: ProvenEnvironment = field(default_factory=ProvenEnvironment)
    code_overlays: CodeOverlays = field(default_factory=CodeOverlays)

    def __post_init__(self) -> None:
        if self.schema_version != GENOME_SCHEMA_VERSION:
            raise GenomeValidationError(
                f"Unsupported genome schema_version={self.schema_version} "
                f"(expected {GENOME_SCHEMA_VERSION})"
            )
        gid = self.genome_id.strip()
        if not _GENOME_ID_RE.match(gid):
            raise GenomeValidationError(f"Invalid genome_id '{self.genome_id}'")
        cats = tuple(
            sorted({str(c).strip().lower() for c in self.target_categories if str(c).strip()})
        )
        if not cats:
            raise GenomeValidationError("SwarmGenome.target_categories must be non-empty")
        object.__setattr__(self, "genome_id", gid)
        object.__setattr__(self, "target_categories", cats)
        if self.parent_genome_id is not None:
            pgid = self.parent_genome_id.strip()
            object.__setattr__(self, "parent_genome_id", pgid or None)
        validate_genome_compatibility(self)

    @classmethod
    def build(
        cls,
        *,
        layers: GenomeLayers,
        parent_genome_id: str | None = None,
        target_categories: Sequence[str] = ("general",),
        proven_environment: ProvenEnvironment | None = None,
        code_overlays: CodeOverlays | None = None,
        genome_id: str | None = None,
    ) -> SwarmGenome:
        env = proven_environment or ProvenEnvironment()
        overlays = code_overlays or CodeOverlays()
        gid = (
            genome_id
            if genome_id is not None
            else compute_genome_id(
                schema_version=GENOME_SCHEMA_VERSION,
                parent_genome_id=parent_genome_id,
                target_categories=target_categories,
                proven_environment=env,
                layers=layers,
                code_overlays=overlays,
            )
        )
        return cls(
            schema_version=GENOME_SCHEMA_VERSION,
            genome_id=gid,
            parent_genome_id=parent_genome_id,
            target_categories=tuple(target_categories),
            proven_environment=env,
            layers=layers,
            code_overlays=overlays,
        )

    def canonical_hash_id(self) -> str:
        """Recompute the canonical content-addressed id for this genome's content."""
        return compute_genome_id(
            schema_version=self.schema_version,
            parent_genome_id=self.parent_genome_id,
            target_categories=self.target_categories,
            proven_environment=self.proven_environment,
            layers=self.layers,
            code_overlays=self.code_overlays,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "genome_id": self.genome_id,
            "parent_genome_id": self.parent_genome_id,
            "target_categories": list(self.target_categories),
            "proven_environment": self.proven_environment.to_dict(),
            "layers": self.layers.to_dict(),
            "code_overlays": self.code_overlays.to_dict(),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=True)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SwarmGenome:
        layers = GenomeLayers.from_dict(data["layers"])
        env = ProvenEnvironment.from_dict(data.get("proven_environment") or {})
        overlays = CodeOverlays.from_dict(data.get("code_overlays") or {})
        cats = tuple(str(c) for c in data.get("target_categories") or ("general",))
        raw_parent = data.get("parent_genome_id")
        parent = str(raw_parent) if raw_parent is not None else None
        raw_gid = data.get("genome_id")
        gid = (
            str(raw_gid)
            if raw_gid not in (None, "")
            else compute_genome_id(
                schema_version=int(data.get("schema_version", GENOME_SCHEMA_VERSION)),
                parent_genome_id=parent,
                target_categories=cats,
                proven_environment=env,
                layers=layers,
                code_overlays=overlays,
            )
        )
        return cls(
            schema_version=int(data.get("schema_version", GENOME_SCHEMA_VERSION)),
            genome_id=gid,
            parent_genome_id=parent,
            target_categories=cats,
            proven_environment=env,
            layers=layers,
            code_overlays=overlays,
        )

    def to_config_propose_params(self) -> dict[str, Any]:
        """Compile all 6 layers into a schema-valid `config.propose` parameter payload."""
        opening = self.layers.trajectories.opening
        policy_cfg = copy.deepcopy(dict(self.layers.reflexes.control_policy_config))
        policy_cfg["genome_id"] = self.genome_id
        policy_cfg["workspace_mode"] = self.layers.roster.workspace_mode
        if self.layers.trajectories.transitions:
            policy_cfg["genome_transitions"] = self.layers.trajectories.to_dict()["transitions"]
        if (
            self.layers.early_pruning.max_cost_without_verified_lift_usd is not None
            or self.layers.early_pruning.min_checkpoint_score_by_phase_2 is not None
        ):
            policy_cfg["early_pruning"] = self.layers.early_pruning.to_dict()
        if self.layers.reflexes.diagnostic_configs:
            policy_cfg["diagnostic_configs"] = {
                k: copy.deepcopy(dict(v))
                for k, v in sorted(self.layers.reflexes.diagnostic_configs.items())
            }
        policy_cfg["surface_config"] = self.layers.surface.to_dict()

        interaction_cfg: dict[str, Any] = {}
        if self.layers.surface.brief_overrides:
            interaction_cfg["brief_overrides"] = dict(self.layers.surface.brief_overrides)
        if self.layers.surface.nudge_template is not None:
            interaction_cfg["nudge_template"] = self.layers.surface.nudge_template

        params: dict[str, Any] = {
            "topology": opening.topology,
            "interaction": opening.interaction,
            "decision": opening.decision,
            "control_policy": self.layers.reflexes.control_policy,
            "control_policy_config": policy_cfg,
            "agents": [slot.to_agent_spec() for slot in self.layers.roster.slots],
        }
        if interaction_cfg:
            params["interaction_config"] = interaction_cfg
        return params


BUILTIN_DEFAULT_GENOME: SwarmGenome = SwarmGenome.build(
    genome_id=BUILTIN_DEFAULT_GENOME_ID,
    parent_genome_id=None,
    target_categories=(
        "general",
        "bugfix",
        "feature",
        "refactor",
        "testing",
        "performance",
        "security",
        "docs",
        "research",
    ),
    layers=GenomeLayers(
        trajectories=TrajectoryLayer(
            opening=PhaseSpec(
                topology="isolated",
                interaction="independent_exploration",
                decision="majority",
            ),
            transitions={
                "isolated/independent_exploration/majority": {
                    "on_phase_exit": PhaseSpec(
                        topology="blackboard",
                        interaction="peer_review",
                        decision="majority",
                    ),
                    "on_stagnation": PhaseSpec(
                        topology="blackboard",
                        interaction="synthesis",
                        decision="majority",
                    ),
                }
            },
        ),
        roster=RosterLayer(workspace_mode="shared", slots=()),
        reflexes=ReflexLayer(control_policy="hybrid"),
        surface=SurfaceLayer(pack_ids=("participant",)),
        intake_routing=IntakeRoutingLayer(exploration_rate=0.10),
        early_pruning=EarlyPruningLayer(),
    ),
)


@dataclass(frozen=True, slots=True)
class OverlayCertificationItem:
    """Certification result for one Option-B overlay file."""

    overlay_id: str
    kind: str
    rel_path: str
    sha256: str
    certified: bool
    error: str | None = None
    registered_id: str | None = None
    duration_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "overlay_id": self.overlay_id,
            "kind": self.kind,
            "rel_path": self.rel_path,
            "sha256": self.sha256,
            "certified": self.certified,
            "error": self.error,
            "registered_id": self.registered_id,
            "duration_ms": self.duration_ms,
        }


@dataclass(frozen=True, slots=True)
class GenomeCertificationReport:
    """Aggregate Option-B sandbox certification report for a `SwarmGenome`."""

    genome_id: str
    certified: bool
    items: tuple[OverlayCertificationItem, ...] = ()
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "genome_id": self.genome_id,
            "certified": self.certified,
            "items": [item.to_dict() for item in self.items],
            "error": self.error,
        }


@runtime_checkable
class GenomeStorePort(Protocol):
    """Driven port for storing, certifying, and loading 6-layer `SwarmGenome` bundles."""

    def save(
        self,
        genome: SwarmGenome,
        *,
        overlay_files: Mapping[str, bytes] | None = None,
    ) -> GenomeCertificationReport: ...

    def get(self, genome_id: str) -> SwarmGenome | None: ...

    def list_genomes(self) -> tuple[SwarmGenome, ...]: ...

    def certify_overlays(
        self,
        genome: SwarmGenome,
        *,
        overlay_files: Mapping[str, bytes] | None = None,
    ) -> GenomeCertificationReport: ...

    def load_certified_plugins(self, genome_id: str) -> tuple[PluginInterface, ...]: ...


__all__ = [
    "ALLOWED_OVERLAY_PLUGIN_KINDS",
    "BUILTIN_DEFAULT_GENOME",
    "BUILTIN_DEFAULT_GENOME_ID",
    "GENOME_SCHEMA_VERSION",
    "MAX_GENOME_SLOTS",
    "VALID_ON_BREACH_ACTIONS",
    "VALID_WORKSPACE_MODES",
    "CodeOverlays",
    "EarlyPruningLayer",
    "FallbackPairingSpec",
    "GenomeCertificationReport",
    "GenomeLayers",
    "GenomeStorePort",
    "GenomeValidationError",
    "IntakeRoutingLayer",
    "OverlayCertificationItem",
    "PackOverlaySpec",
    "PhaseSpec",
    "PluginOverlaySpec",
    "ProvenEnvironment",
    "ReflexLayer",
    "RosterLayer",
    "RosterSlotSpec",
    "SurfaceLayer",
    "SwarmGenome",
    "TrajectoryLayer",
    "compute_genome_id",
    "validate_genome_compatibility",
]
