"""Pure unit tests for session domain models, capability descriptors, and resolved settings."""

from __future__ import annotations

import json

import pytest

from swarm_harness.core.domain import (
    LABEL_SWARM_AGENT,
    LABEL_SWARM_HARNESS,
    LABEL_SWARM_RUN,
    CapabilitySupports,
    CwdRebindStrategy,
    HarnessCapabilityDescriptor,
    HealthCapabilities,
    LimitCapabilities,
    LimitKind,
    PermissionChangeSupport,
    ResolvedLaunchSettings,
    RunId,
    SessionEvent,
    SessionEventKind,
    SessionSpawnSpec,
    SessionState,
    SessionStatus,
)


@pytest.mark.unit
def test_capability_descriptor_round_trip_matches_arch_10_7() -> None:
    desc = HarnessCapabilityDescriptor(
        harness="codex",
        harness_version="0.174.0",
        provider="openai",
        models=("gpt-6.2-sol", "o3"),
        default_model="gpt-6.2-sol",
        options={"effort": ("low", "medium", "high", "xhigh")},
        supports=CapabilitySupports(
            deliver_message_midrun=True,
            idle_detection="hc_status",
            token_usage="session_log",
            cost_reporting=False,
            permission_change_midrun=PermissionChangeSupport.REQUIRES_RESTART,
            mcp_tools=True,
        ),
        health=HealthCapabilities(
            preflight_probe=True,
            probe_timeout_s=90,
            heartbeat="status_events",
            staleness_detection=("idle", "no_progress", "tool_loop"),
        ),
        limits=LimitCapabilities(
            detects=(
                LimitKind.RATE_LIMIT,
                LimitKind.QUOTA_EXHAUSTED,
                LimitKind.CONTEXT_WINDOW_EXCEEDED,
                LimitKind.MODEL_UNAVAILABLE,
            ),
            fallbacks=("retry", "switch_model", "compact_context", "reduce_concurrency"),
            retry_hint=True,
        ),
        cwd_rebind_strategy=CwdRebindStrategy.SYMLINK_LIVE,
    )

    encoded = json.dumps(desc.to_dict(), sort_keys=True)
    rebuilt = HarnessCapabilityDescriptor.from_dict(json.loads(encoded))
    assert rebuilt == desc
    assert rebuilt.supports_effort("xhigh") is True
    assert rebuilt.supports_effort("ultra") is False


@pytest.mark.unit
def test_resolved_launch_settings_round_trip_and_comparison() -> None:
    s1 = ResolvedLaunchSettings(
        harness="codex",
        harness_version="0.174.0",
        provider="openai",
        requested_model="default",
        resolved_model="gpt-6.2-sol",
        requested_effort=None,
        resolved_effort="medium",
        permission_profile="workspace_write",
        argv=("codex", "--no-daemon", "--model", "gpt-6.2-sol"),
        flags={"sandbox": "workspace-write", "ask_for_approval": "on-request"},
        env_keys=("OPENAI_API_KEY", "SWARM_AGENT_ID"),
        cwd="/tmp/ws-a",
        mcp_enabled=True,
        cwd_rebind_strategy=CwdRebindStrategy.SYMLINK_LIVE,
        harness_specific={"no_daemon": True},
    )
    s2 = ResolvedLaunchSettings(
        harness="codex",
        harness_version="0.174.0",
        provider="openai",
        requested_model="gpt-6.2-sol",
        resolved_model="gpt-6.2-sol",
        requested_effort="medium",
        resolved_effort="medium",
        permission_profile="workspace_write",
        argv=("codex", "--no-daemon", "--model", "gpt-6.2-sol"),
        flags={"ask_for_approval": "on-request", "sandbox": "workspace-write"},
        env_keys=("SWARM_AGENT_ID",),
        cwd="/tmp/ws-b",
        mcp_enabled=True,
        cwd_rebind_strategy=CwdRebindStrategy.SYMLINK_LIVE,
        harness_specific={"no_daemon": True},
    )
    s3 = ResolvedLaunchSettings(
        harness="codex",
        harness_version="0.174.0",
        provider="openai",
        requested_model="gpt-6.2-sol",
        resolved_model="gpt-6.2-sol",
        requested_effort="xhigh",
        resolved_effort="xhigh",
        permission_profile="workspace_write",
        argv=("codex", "--no-daemon", "--model", "gpt-6.2-sol"),
        flags={"sandbox": "workspace-write", "ask_for_approval": "on-request"},
        mcp_enabled=True,
    )

    rebuilt = ResolvedLaunchSettings.from_dict(json.loads(json.dumps(s1.to_dict())))
    assert rebuilt == s1
    # s1 and s2 had different requested aliases/cwd, but resolved to identical runtime settings.
    assert s1.pairing_fingerprint() == s2.pairing_fingerprint()
    assert s1.diff(s2) == {}
    # s3 differs on resolved_effort and harness_specific.
    assert s1.pairing_fingerprint() != s3.pairing_fingerprint()
    diff = s1.diff(s3)
    assert diff["resolved_effort"] == ("medium", "xhigh")


@pytest.mark.unit
def test_session_spawn_spec_enforces_mandatory_swarm_labels() -> None:
    spec = SessionSpawnSpec(
        run_id=RunId("run_42"),
        agent_id="ada",
        harness="codex",
        argv=("codex", "--no-daemon"),
        labels={"swarm_run": "spoofed", "custom": "value"},
    )
    labels = spec.effective_labels()
    assert labels[LABEL_SWARM_RUN] == "run_42"
    assert labels[LABEL_SWARM_AGENT] == "ada"
    assert labels[LABEL_SWARM_HARNESS] == "codex"
    assert labels["custom"] == "value"
    assert spec.no_parent is True
    assert spec.outlive_parent is True


@pytest.mark.unit
def test_session_status_and_event_round_trip_and_state_helpers() -> None:
    assert SessionState.IDLE.is_ready_for_turn_send() is True
    assert SessionState.DONE.is_ready_for_turn_send() is True
    assert SessionState.WORKING.is_ready_for_turn_send() is False
    assert SessionState.BLOCKED.is_ready_for_turn_send() is False
    assert SessionState.EXITED.is_terminal() is True
    assert SessionState.IDLE.is_terminal() is False

    status = SessionStatus(
        session_id="t7",
        state=SessionState.BLOCKED,
        run_id=RunId("run_1"),
        agent_id="ada",
        harness="codex",
        turn=3,
        blocked_kind="permission",
        labels={LABEL_SWARM_RUN: "run_1", LABEL_SWARM_AGENT: "ada", LABEL_SWARM_HARNESS: "codex"},
        no_parent=True,
        outlive_parent=True,
    )
    assert SessionStatus.from_dict(json.loads(json.dumps(status.to_dict()))) == status

    event = SessionEvent(
        seq=5,
        session_id="t7",
        kind=SessionEventKind.LIMIT,
        run_id=RunId("run_1"),
        state=SessionState.ERROR,
        limit=LimitKind.RATE_LIMIT,
        retry_after_s=12.5,
        data={"provider": "openai"},
    )
    assert SessionEvent.from_dict(json.loads(json.dumps(event.to_dict()))) == event
