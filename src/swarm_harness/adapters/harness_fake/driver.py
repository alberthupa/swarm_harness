"""Scriptable in-memory HarnessDriverPort for any harness id (M6-T1).

Used wherever a run needs a pairing whose real driver is not under test: prototype-parity runs
over four harnesses on fakes, and (later in M6) health/limit fixtures. It resolves model/effort
aliases deterministically, records trust leases in memory, and never touches the filesystem.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from swarm_harness.core.domain import (
    CapabilitySupports,
    CwdRebindStrategy,
    HarnessCapabilityDescriptor,
    HarnessLaunchRequest,
    HealthCapabilities,
    LimitCapabilities,
    LimitKind,
    PermissionChangeSupport,
    ResolvedLaunchPlan,
    ResolvedLaunchSettings,
    RunId,
    SessionSpawnSpec,
    TrustLease,
    TrustReconciliationReport,
)

_DEFAULT_ALIASES: frozenset[str] = frozenset({"default", "latest"})


def fake_harness_capability_descriptor(
    harness_id: str,
    *,
    version: str = "fake-1.0.0",
    provider: str = "fake",
    models: Sequence[str] = ("fake-model",),
    default_model: str = "fake-model",
) -> HarnessCapabilityDescriptor:
    """Fully capable descriptor (mid-run messaging, telemetry, probe, all limit kinds)."""
    return HarnessCapabilityDescriptor(
        harness=harness_id,
        harness_version=version,
        provider=provider,
        models=tuple(models),
        default_model=default_model,
        options={"effort": ("low", "medium", "high", "xhigh", "max")},
        supports=CapabilitySupports(
            deliver_message_midrun=True,
            idle_detection="hc_status",
            token_usage="session_log",
            cost_reporting=True,
            permission_change_midrun=PermissionChangeSupport.LIVE,
            mcp_tools=True,
        ),
        health=HealthCapabilities(
            preflight_probe=True,
            probe_timeout_s=5,
            heartbeat="status_events",
            staleness_detection=("idle", "no_progress", "tool_loop"),
        ),
        limits=LimitCapabilities(
            detects=tuple(LimitKind),
            fallbacks=("retry", "switch_model", "compact_context", "reduce_concurrency"),
            retry_hint=True,
        ),
        cwd_rebind_strategy=CwdRebindStrategy.SYMLINK_LIVE,
    )


class FakeHarnessDriver:
    """Deterministic HarnessDriverPort test double, parameterized by harness id."""

    def __init__(
        self,
        harness_id: str,
        *,
        version: str = "fake-1.0.0",
        binary: str | None = None,
        provider: str = "fake",
        default_model: str = "fake-model",
        models: Sequence[str] = (),
        default_effort: str = "medium",
        descriptor_overrides: Mapping[str, object] | None = None,
    ) -> None:
        self._harness_id = harness_id
        self._version = version
        self._binary = binary if binary is not None else harness_id
        self._provider = provider
        self._default_model = default_model
        self._default_effort = default_effort
        known_models = sorted({default_model, *models})
        base = fake_harness_capability_descriptor(
            harness_id,
            version=version,
            provider=provider,
            models=known_models,
            default_model=default_model,
        )
        self._descriptor = (
            HarnessCapabilityDescriptor.from_dict({**base.to_dict(), **dict(descriptor_overrides)})
            if descriptor_overrides
            else base
        )
        self._leases: dict[str, TrustLease] = {}
        self._lease_seq = 0

    @property
    def harness_id(self) -> str:
        return self._harness_id

    @property
    def active_leases(self) -> Mapping[str, TrustLease]:
        return dict(self._leases)

    def capability_descriptor(self) -> HarnessCapabilityDescriptor:
        return self._descriptor

    def resolve_launch(self, request: HarnessLaunchRequest) -> ResolvedLaunchPlan:
        requested_model = request.model or "default"
        resolved_model = (
            self._default_model if requested_model in _DEFAULT_ALIASES else requested_model
        )
        resolved_effort = request.effort if request.effort is not None else self._default_effort
        flags = {"model": resolved_model, "effort": resolved_effort}
        argv = (self._binary, "--model", resolved_model, "--effort", resolved_effort)
        resolved = ResolvedLaunchSettings(
            harness=self._harness_id,
            harness_version=self._version,
            provider=self._provider,
            requested_model=requested_model,
            resolved_model=resolved_model,
            requested_effort=request.effort,
            resolved_effort=resolved_effort,
            permission_profile=request.permission_profile,
            argv=argv,
            flags=flags,
            env_keys=tuple(request.env.keys()),
            cwd=request.cwd,
            mcp_enabled=bool(request.mcp_config),
            cwd_rebind_strategy=self._descriptor.cwd_rebind_strategy,
            harness_specific={"driver": "fake"},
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
        self._lease_seq += 1
        lease = TrustLease(
            lease_id=f"fake_{self._harness_id}_{self._lease_seq:04d}",
            harness=self._harness_id,
            run_id=run_id,
            agent_id=agent_id,
            workspace_path=workspace_path,
            owner_pid=0,
        )
        self._leases[lease.lease_id] = lease
        return lease

    def teardown_trust(self, lease: TrustLease) -> None:
        self._leases.pop(lease.lease_id, None)

    def reconcile_trust(
        self,
        *,
        active_run_ids: Sequence[RunId] | None = None,
    ) -> TrustReconciliationReport:
        removed: list[str] = []
        if active_run_ids is not None:
            keep = set(active_run_ids)
            for lease_id, lease in sorted(self._leases.items()):
                if lease.run_id not in keep:
                    del self._leases[lease_id]
                    removed.append(lease_id)
        return TrustReconciliationReport(removed_lease_ids=tuple(removed))


__all__ = ["FakeHarnessDriver", "fake_harness_capability_descriptor"]
