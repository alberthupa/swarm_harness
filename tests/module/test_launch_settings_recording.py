"""Module tests for capability descriptor & resolved launch settings recording (M3-T4)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from swarm_harness.adapters.harness_codex import (
    CODEX_DEFAULT_EFFORT,
    CODEX_DEFAULT_MODEL,
    CodexHarnessDriver,
)
from swarm_harness.adapters.session_fake import (
    FakeSessionAdapter,
    default_fake_capability_descriptor,
)
from swarm_harness.adapters.storage_sqlite import SqliteStorageAdapter
from swarm_harness.core.domain import (
    Actor,
    ActorKind,
    CommandId,
    CommandStatus,
    Envelope,
    EnvelopeId,
    HarnessCapabilityDescriptor,
    HarnessDriverPort,
    HarnessLaunchRequest,
    PrimitiveMode,
    ResolvedLaunchPlan,
    ResolvedLaunchSettings,
    RunId,
    SessionSpawnSpec,
    TrustLease,
    TrustReconciliationReport,
    compare_agent_settings,
)
from swarm_harness.core.kernel import (
    CommandBus,
    ReplayEngine,
    SessionSpawnEffectDispatcher,
    load_projection_set,
    register_agent_launch_handlers,
)


class _StubAliasResolvingDriver:
    """Test double HarnessDriverPort that resolves aliases & defaults into concrete settings."""

    def __init__(self, *, harness_id: str = "fake", version: str = "fake-2.1.0") -> None:
        self._harness_id = harness_id
        self._version = version
        self._descriptor = HarnessCapabilityDescriptor.from_dict(
            {
                **default_fake_capability_descriptor(harness_id).to_dict(),
                "harness_version": version,
                "models": ["fake-model-v2", "fake-model-fast"],
                "default_model": "fake-model-v2",
            }
        )

    @property
    def harness_id(self) -> str:
        return self._harness_id

    def capability_descriptor(self) -> HarnessCapabilityDescriptor:
        return self._descriptor

    def resolve_launch(self, request: HarnessLaunchRequest) -> ResolvedLaunchPlan:
        requested_model = request.model or "default"
        resolved_model = (
            "fake-model-v2" if requested_model in {"default", "latest"} else requested_model
        )
        requested_effort = request.effort
        resolved_effort = requested_effort if requested_effort is not None else "medium"
        profile = request.permission_profile
        flags = {
            "model": resolved_model,
            "effort": resolved_effort,
            "sandbox": "read-only" if profile == "read_only" else "workspace-write",
        }
        argv = (
            "fake-bin",
            "--model",
            resolved_model,
            "--effort",
            resolved_effort,
            "--sandbox",
            flags["sandbox"],
        )
        resolved = ResolvedLaunchSettings(
            harness=self._harness_id,
            harness_version=self._version,
            provider="fake",
            requested_model=requested_model,
            resolved_model=resolved_model,
            requested_effort=requested_effort,
            resolved_effort=resolved_effort,
            permission_profile=profile,
            argv=argv,
            flags=flags,
            env_keys=tuple(request.env.keys()),
            cwd=request.cwd,
            mcp_enabled=bool(request.mcp_config),
            cwd_rebind_strategy=self._descriptor.cwd_rebind_strategy,
            harness_specific={"driver": "stub"},
        )
        spec = SessionSpawnSpec(
            run_id=request.run_id,
            agent_id=request.agent_id,
            harness=self._harness_id,
            argv=argv,
            cwd=request.cwd,
            env=request.env,
            labels=request.labels,
            resolved_settings=resolved,
            capability_descriptor=self._descriptor,
        )
        return ResolvedLaunchPlan(
            spawn_spec=spec,
            resolved_settings=resolved,
            capability_descriptor=self._descriptor,
        )

    def setup_trust(
        self,
        *,
        run_id: RunId,
        agent_id: str,
        workspace_path: str,
    ) -> TrustLease:
        return TrustLease(
            lease_id=f"lease_{agent_id}",
            harness=self._harness_id,
            run_id=run_id,
            agent_id=agent_id,
            workspace_path=workspace_path,
            owner_pid=1,
        )

    def teardown_trust(self, lease: TrustLease) -> None:
        _ = lease

    def reconcile_trust(
        self,
        *,
        active_run_ids: Sequence[RunId] | None = None,
    ) -> TrustReconciliationReport:
        _ = active_run_ids
        return TrustReconciliationReport()


def _user_cmd(
    run_id: RunId,
    cmd_id: str,
    primitive: str,
    params: dict[str, object],
) -> Envelope:
    return Envelope(
        envelope_id=EnvelopeId(f"env_{cmd_id}"),
        command_id=CommandId(cmd_id),
        run_id=run_id,
        actor=Actor(kind=ActorKind.USER, id="albert"),
        mode=PrimitiveMode.COMMAND,
        primitive=primitive,
        params=params,
    )


@pytest.mark.module
def test_resolved_settings_and_descriptors_persisted_replayable_and_comparable(
    tmp_path: Path,
) -> None:
    driver = _StubAliasResolvingDriver()
    assert isinstance(driver, HarnessDriverPort)

    store_dir = tmp_path / "run_store"
    storage = SqliteStorageAdapter(store_dir)
    sessions = FakeSessionAdapter()
    dispatcher = SessionSpawnEffectDispatcher(sessions)
    run_id = RunId("run_resolved_settings_1")

    try:
        bus = CommandBus(storage=storage, effect_dispatcher=dispatcher)
        register_agent_launch_handlers(bus, drivers={"fake": driver})

        bus.dispatch(_user_cmd(run_id, "c1", "run.create", {"aim": "Compare pairings"}))

        # Agent A requests alias "default" and omits effort -> resolves to fake-model-v2 / medium
        reply_a = bus.dispatch(
            _user_cmd(
                run_id,
                "c2",
                "agent.spawn",
                {
                    "agent_id": "ada",
                    "harness": "fake",
                    "model": "default",
                    "options": {"permission_profile": "workspace_write", "cwd": "/tmp/ws-a"},
                },
            )
        )
        assert reply_a.status is CommandStatus.ACCEPTED

        # Agent B requests explicit model & effort -> resolves identically to Agent A
        reply_b = bus.dispatch(
            _user_cmd(
                run_id,
                "c3",
                "agent.spawn",
                {
                    "agent_id": "bo",
                    "harness": "fake",
                    "model": "fake-model-v2",
                    "effort": "medium",
                    "options": {"permission_profile": "workspace_write", "cwd": "/tmp/ws-b"},
                },
            )
        )
        assert reply_b.status is CommandStatus.ACCEPTED

        # Agent C requests high effort + read_only -> resolves differently
        reply_c = bus.dispatch(
            _user_cmd(
                run_id,
                "c4",
                "agent.spawn",
                {
                    "agent_id": "cy",
                    "harness": "fake",
                    "model": "fake-model-v2",
                    "effort": "high",
                    "options": {"permission_profile": "read_only"},
                },
            )
        )
        assert reply_c.status is CommandStatus.ACCEPTED

        # Post-commit SessionSpawnEffectDispatcher spawned all 3 sessions through SessionPort.
        assert len(sessions.list_sessions(run_id=run_id)) == 3
    finally:
        storage.close()

    # Reopen SQLite from disk and verify BOTH persisted projection AND full replay match!
    reopened = SqliteStorageAdapter(store_dir)
    try:
        persisted = load_projection_set(reopened, run_id)
        assert persisted is not None
        replayed = ReplayEngine(reopened).replay(run_id).projections
        assert persisted == replayed

        ada = persisted.roster.agents["ada"]
        bo = persisted.roster.agents["bo"]
        cy = persisted.roster.agents["cy"]

        # Assert RESOLVED settings (not just requested aliases) were recorded.
        assert ada.resolved_settings is not None
        assert ada.resolved_settings.requested_model == "default"
        assert ada.resolved_settings.resolved_model == "fake-model-v2"
        assert ada.resolved_settings.requested_effort is None
        assert ada.resolved_settings.resolved_effort == "medium"
        assert ada.resolved_settings.flags["sandbox"] == "workspace-write"
        assert ada.model == "fake-model-v2"
        assert ada.effort == "medium"
        assert ada.capability_descriptor == driver.capability_descriptor()

        # Ada and Bo resolved identically despite different requested aliases/cwds.
        cmp_ab = compare_agent_settings(ada, bo)
        assert cmp_ab.equivalent is True
        assert cmp_ab.differences == {}
        assert cmp_ab.left_fingerprint == cmp_ab.right_fingerprint

        # Ada and Cy differ on resolved_effort, permission_profile, and flags.
        cmp_ac = compare_agent_settings(ada, cy)
        assert cmp_ac.equivalent is False
        assert cmp_ac.differences["resolved_effort"] == ("medium", "high")
        assert cmp_ac.differences["permission_profile"] == ("workspace_write", "read_only")
        assert cmp_ac.differences["flags"][0]["sandbox"] == "workspace-write"
        assert cmp_ac.differences["flags"][1]["sandbox"] == "read-only"
    finally:
        reopened.close()


@pytest.mark.module
def test_pairing_replace_records_new_resolved_settings_and_history(tmp_path: Path) -> None:
    driver_v1 = _StubAliasResolvingDriver(harness_id="fake", version="fake-1.0.0")
    driver_v2 = _StubAliasResolvingDriver(harness_id="fake_alt", version="fake-2.0.0")

    storage = SqliteStorageAdapter(tmp_path / "replace_store")
    sessions = FakeSessionAdapter()
    run_id = RunId("run_replace_1")

    try:
        bus = CommandBus(
            storage=storage,
            effect_dispatcher=SessionSpawnEffectDispatcher(sessions),
        )
        register_agent_launch_handlers(bus, drivers={"fake": driver_v1, "fake_alt": driver_v2})

        bus.dispatch(_user_cmd(run_id, "c1", "run.create", {"aim": "Fallback test"}))
        bus.dispatch(
            _user_cmd(
                run_id,
                "c2",
                "agent.spawn",
                {"agent_id": "ada", "harness": "fake", "model": "default"},
            )
        )
        bus.dispatch(
            _user_cmd(
                run_id,
                "c3",
                "pairing.replace",
                {
                    "agent_id": "ada",
                    "harness": "fake_alt",
                    "model": "fake-model-fast",
                    "reason": "limit.rate_limit",
                    "options": {"effort": "high", "permission_profile": "read_only"},
                },
            )
        )

        replayed = ReplayEngine(storage).replay(run_id).projections
        ada = replayed.roster.agents["ada"]
        assert ada.harness == "fake_alt"
        assert ada.model == "fake-model-fast"
        assert ada.effort == "high"
        assert ada.resolved_settings is not None
        assert ada.resolved_settings.harness_version == "fake-2.0.0"
        assert ada.capability_descriptor == driver_v2.capability_descriptor()
        assert len(ada.pairing_history) == 2
        assert ada.pairing_history[0]["harness"] == "fake"
        assert ada.pairing_history[1]["harness"] == "fake_alt"
        assert ada.pairing_history[1]["reason"] == "limit.rate_limit"
    finally:
        storage.close()


@pytest.mark.module
def test_real_codex_driver_resolved_settings_persisted_through_bus(tmp_path: Path) -> None:
    codex_driver = CodexHarnessDriver(
        codex_binary="codex",
        harness_version="0.174.0",
        codex_home=tmp_path / "codex_home",
    )
    storage = SqliteStorageAdapter(tmp_path / "codex_store")
    sessions = FakeSessionAdapter()
    run_id = RunId("run_codex_record")

    try:
        bus = CommandBus(
            storage=storage,
            effect_dispatcher=SessionSpawnEffectDispatcher(sessions),
        )
        register_agent_launch_handlers(bus, drivers={"codex": codex_driver})

        bus.dispatch(_user_cmd(run_id, "c1", "run.create", {"aim": "Verify codex recording"}))
        bus.dispatch(
            _user_cmd(
                run_id,
                "c2",
                "agent.spawn",
                {
                    "agent_id": "codex_default",
                    "harness": "codex",
                    "model": "default",
                    "options": {"cwd": str(tmp_path), "permission_profile": "read_only"},
                },
            )
        )
        bus.dispatch(
            _user_cmd(
                run_id,
                "c3",
                "agent.spawn",
                {
                    "agent_id": "codex_xhigh",
                    "harness": "codex",
                    "model": "o3",
                    "effort": "xhigh",
                    "options": {"cwd": str(tmp_path), "permission_profile": "read_only"},
                },
            )
        )

        replayed = ReplayEngine(storage).replay(run_id).projections
        rec_a = replayed.roster.agents["codex_default"]
        rec_b = replayed.roster.agents["codex_xhigh"]

        assert rec_a.resolved_settings is not None
        assert rec_a.resolved_settings.requested_model == "default"
        assert rec_a.resolved_settings.resolved_model == CODEX_DEFAULT_MODEL
        assert rec_a.resolved_settings.resolved_effort == CODEX_DEFAULT_EFFORT
        assert rec_a.capability_descriptor == codex_driver.capability_descriptor()

        cmp = compare_agent_settings(rec_a, rec_b)
        assert cmp.equivalent is False
        assert cmp.differences["resolved_model"] == (CODEX_DEFAULT_MODEL, "o3")
        assert cmp.differences["resolved_effort"] == (CODEX_DEFAULT_EFFORT, "xhigh")
    finally:
        storage.close()
