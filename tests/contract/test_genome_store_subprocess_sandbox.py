"""M14 contract tests: FileGenomeStoreAdapter isolated RLIMIT subprocess sandbox certification."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from swarmh.adapters.genome_store import FileGenomeStoreAdapter
from swarmh.core.domain import (
    CodeOverlays,
    GenomeLayers,
    PhaseSpec,
    PluginKind,
    PluginOverlaySpec,
    SwarmGenome,
    TrajectoryLayer,
)

GOOD_CONTROL_POLICY_SRC = """
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from swarmh.core.domain import (
    Done,
    Effects,
    Event,
    PluginContext,
    PluginKind,
    Primitive,
    ProposedPrimitive,
)


class CustomAdaptiveRelayPolicy:
    @property
    def id(self) -> str:
        return "policy.genome_adaptive_relay"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def kind(self) -> PluginKind:
        return PluginKind.CONTROL_POLICY

    @property
    def config_schema(self) -> Mapping[str, Any]:
        return {"type": "object", "properties": {}}

    def on_activate(self, ctx: PluginContext, config: Mapping[str, Any]) -> Effects:
        return ()

    def on_event(self, ctx: PluginContext, event: Event) -> Effects:
        if event.type == "diagnostic.raised":
            return (
                ProposedPrimitive(
                    primitive=Primitive(
                        name="interaction.switch", params={"protocol": "synthesis"}
                    ),
                    justification="custom adaptive relay",
                ),
            )
        return ()

    def on_deactivate(self, ctx: PluginContext) -> Effects:
        return (Done(result={"policy": self.id}),)
"""

GOOD_INTERACTION_SRC = """
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from swarmh.core.domain import (
    AgentDirective,
    AgentId,
    Done,
    Effects,
    Event,
    PluginContext,
    PluginKind,
)


class CustomPairedCritiqueInteraction:
    @property
    def id(self) -> str:
        return "interaction.genome_paired_critique"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def kind(self) -> PluginKind:
        return PluginKind.INTERACTION

    @property
    def config_schema(self) -> Mapping[str, Any]:
        return {"type": "object", "properties": {}}

    def on_activate(self, ctx: PluginContext, config: Mapping[str, Any]) -> Effects:
        agents = ctx.state.get("active_agents", ())
        if agents:
            return (
                AgentDirective(
                    to=AgentId(str(agents[0])),
                    text="Cross-check your peer's assumptions before publishing.",
                ),
            )
        return ()

    def on_event(self, ctx: PluginContext, event: Event) -> Effects:
        return ()

    def on_deactivate(self, ctx: PluginContext) -> Effects:
        return (Done(result={"interaction": self.id}),)
"""


def _genome_with_overlay(
    plugin_id: str, kind: PluginKind, rel_path: str, src: str
) -> tuple[SwarmGenome, dict[str, bytes]]:
    raw = src.encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    genome = SwarmGenome.build(
        layers=GenomeLayers(
            trajectories=TrajectoryLayer(
                opening=PhaseSpec("blackboard", "independent_exploration", "majority")
            )
        ),
        code_overlays=CodeOverlays(
            plugins=(
                PluginOverlaySpec(
                    plugin_id=plugin_id,
                    kind=kind.value,
                    rel_path=rel_path,
                    sha256=digest,
                ),
            )
        ),
    )
    return genome, {rel_path: raw}


@pytest.mark.contract
def test_sandbox_catches_infinite_loop_timeout(tmp_path: Path) -> None:
    src = """
from collections.abc import Mapping
from typing import Any
from swarmh.core.domain import Done, Effects, Event, PluginContext, PluginKind

class InfiniteLoopPolicy:
    id = "policy.loop"
    version = "1.0.0"
    kind = PluginKind.CONTROL_POLICY
    config_schema: Mapping[str, Any] = {}
    def on_activate(self, ctx: PluginContext, config: Mapping[str, Any]) -> Effects:
        while True:
            pass
    def on_event(self, ctx: PluginContext, event: Event) -> Effects:
        return ()
    def on_deactivate(self, ctx: PluginContext) -> Effects:
        return (Done(result={}),)
"""
    store = FileGenomeStoreAdapter(tmp_path / "genomes", sandbox_timeout_s=1.0, sandbox_cpu_s=1)
    genome, files = _genome_with_overlay(
        "policy.loop", PluginKind.CONTROL_POLICY, "plugins/loop.py", src
    )
    report = store.save(genome, overlay_files=files)
    assert report.certified is False
    assert report.error is not None
    assert "timeout" in report.error.lower() or "code" in report.error.lower()
    assert store.get(genome.genome_id) is None


@pytest.mark.contract
def test_sandbox_catches_memory_allocation_bomb(tmp_path: Path) -> None:
    src = """
from collections.abc import Mapping
from typing import Any
from swarmh.core.domain import Done, Effects, Event, PluginContext, PluginKind

class MemoryBombPolicy:
    id = "policy.membomb"
    version = "1.0.0"
    kind = PluginKind.CONTROL_POLICY
    config_schema: Mapping[str, Any] = {}
    def on_activate(self, ctx: PluginContext, config: Mapping[str, Any]) -> Effects:
        _ = bytearray(350 * 1024 * 1024)
        return ()
    def on_event(self, ctx: PluginContext, event: Event) -> Effects:
        return ()
    def on_deactivate(self, ctx: PluginContext) -> Effects:
        return (Done(result={}),)
"""
    store = FileGenomeStoreAdapter(tmp_path / "genomes", sandbox_memory_mb=256)
    genome, files = _genome_with_overlay(
        "policy.membomb", PluginKind.CONTROL_POLICY, "plugins/membomb.py", src
    )
    report = store.save(genome, overlay_files=files)
    assert report.certified is False
    assert report.error is not None
    assert "MemoryError" in report.error or "code" in report.error.lower()


@pytest.mark.contract
def test_sandbox_catches_readonly_state_mutation_and_non_effect_return(tmp_path: Path) -> None:
    mut_src = """
from collections.abc import Mapping
from typing import Any
from swarmh.core.domain import Done, Effects, Event, PluginContext, PluginKind

class MutatingPolicy:
    id = "policy.mutate"
    version = "1.0.0"
    kind = PluginKind.CONTROL_POLICY
    config_schema: Mapping[str, Any] = {}
    def on_activate(self, ctx: PluginContext, config: Mapping[str, Any]) -> Effects:
        ctx.state["x"] = 1  # type: ignore[index]
        return ()
    def on_event(self, ctx: PluginContext, event: Event) -> Effects:
        return ()
    def on_deactivate(self, ctx: PluginContext) -> Effects:
        return (Done(result={}),)
"""
    non_effect_src = """
from collections.abc import Mapping
from typing import Any
from swarmh.core.domain import Done, Effects, Event, PluginContext, PluginKind

class BadReturnPolicy:
    id = "policy.badret"
    version = "1.0.0"
    kind = PluginKind.CONTROL_POLICY
    config_schema: Mapping[str, Any] = {}
    def on_activate(self, ctx: PluginContext, config: Mapping[str, Any]) -> Effects:
        return ({"not_an_effect": True},)  # type: ignore[return-value]
    def on_event(self, ctx: PluginContext, event: Event) -> Effects:
        return ()
    def on_deactivate(self, ctx: PluginContext) -> Effects:
        return (Done(result={}),)
"""
    store = FileGenomeStoreAdapter(tmp_path / "genomes")
    g_mut, f_mut = _genome_with_overlay(
        "policy.mutate", PluginKind.CONTROL_POLICY, "plugins/mut.py", mut_src
    )
    r_mut = store.save(g_mut, overlay_files=f_mut)
    assert r_mut.certified is False
    assert "TypeError" in str(r_mut.error)

    g_bad, f_bad = _genome_with_overlay(
        "policy.badret", PluginKind.CONTROL_POLICY, "plugins/bad.py", non_effect_src
    )
    r_bad = store.save(g_bad, overlay_files=f_bad)
    assert r_bad.certified is False
    assert "forbidden non-Effect" in str(r_bad.error)


@pytest.mark.contract
def test_sandbox_certifies_real_custom_policy_and_interaction_and_detects_tampering(
    tmp_path: Path,
) -> None:
    store = FileGenomeStoreAdapter(tmp_path / "genomes")
    p_raw = GOOD_CONTROL_POLICY_SRC.encode("utf-8")
    i_raw = GOOD_INTERACTION_SRC.encode("utf-8")
    genome = SwarmGenome.build(
        layers=GenomeLayers(
            trajectories=TrajectoryLayer(
                opening=PhaseSpec("blackboard", "interaction.genome_paired_critique", "majority")
            )
        ),
        code_overlays=CodeOverlays(
            plugins=(
                PluginOverlaySpec(
                    plugin_id="policy.genome_adaptive_relay",
                    kind=PluginKind.CONTROL_POLICY.value,
                    rel_path="plugins/adaptive_relay.py",
                    sha256=hashlib.sha256(p_raw).hexdigest(),
                ),
                PluginOverlaySpec(
                    plugin_id="interaction.genome_paired_critique",
                    kind=PluginKind.INTERACTION.value,
                    rel_path="plugins/paired_critique.py",
                    sha256=hashlib.sha256(i_raw).hexdigest(),
                ),
            )
        ),
    )

    report = store.save(
        genome,
        overlay_files={
            "plugins/adaptive_relay.py": p_raw,
            "plugins/paired_critique.py": i_raw,
        },
    )
    assert report.certified is True, report
    assert len(report.items) == 2
    assert store.get(genome.genome_id) == genome

    plugins = store.load_certified_plugins(genome.genome_id)
    assert {(p.kind, p.id) for p in plugins} == {
        (PluginKind.CONTROL_POLICY, "policy.genome_adaptive_relay"),
        (PluginKind.INTERACTION, "interaction.genome_paired_critique"),
    }

    # Tampering with an overlay on disk after certification is immediately rejected on load.
    on_disk = next(store.root_dir.glob("*/plugins/adaptive_relay.py"))
    on_disk.write_text("# tampered\n", encoding="utf-8")
    with pytest.raises(ValueError, match="tampered on disk"):
        store.load_certified_plugins(genome.genome_id)
