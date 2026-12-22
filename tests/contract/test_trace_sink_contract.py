"""M12 contract tests: TraceSinkPort conformance across Fake, Noop, loopback Neon, & live Neon."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from swarmh.adapters.telemetry_neon import (
    NEON_DDL_STATEMENTS,
    FakeTraceSinkAdapter,
    NeonTraceSinkAdapter,
    NoopTraceSinkAdapter,
    parse_neon_endpoint,
)
from swarmh.core.domain import (
    Actor,
    ActorKind,
    Event,
    EventId,
    PhaseId,
    RunId,
    RunTelemetrySummary,
    TraceSinkError,
    TraceSinkPort,
)


class MockNeonSqlServer:
    """In-process stdlib HTTP server speaking Neon's Serverless `/sql` JSON protocol."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self.status_code = 200
        self.error_body = ""
        self.events: dict[tuple[str, int], list[Any]] = {}
        self.runs: dict[str, list[Any]] = {}
        self.instances: dict[str, list[Any]] = {}
        self.genomes: dict[str, list[Any]] = {}
        self.verdicts: dict[str, list[Any]] = {}
        self.ddl_seen: list[str] = []

        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                del format, args

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                body = json.loads(raw) if raw else {}
                headers = {k.lower(): v for k, v in self.headers.items()}
                with parent.lock:
                    parent.requests.append({"path": self.path, "headers": headers, "body": body})
                    code = parent.status_code
                    err = parent.error_body
                    if code == 200:
                        statements = (
                            body["queries"]
                            if "queries" in body
                            else [
                                {"query": body.get("query", ""), "params": body.get("params", [])}
                            ]
                        )
                        for stmt in statements:
                            sql = str(stmt.get("query", ""))
                            params = list(stmt.get("params", []))
                            if sql.startswith("CREATE TABLE"):
                                parent.ddl_seen.append(sql)
                            elif "INTO swarmh_instances" in sql:
                                parent.instances[str(params[0])] = params
                            elif "INTO swarmh_runs" in sql:
                                parent.runs[str(params[0])] = params
                            elif "INTO swarmh_events" in sql:
                                key = (str(params[0]), int(params[1]))
                                parent.events.setdefault(key, params)  # ON CONFLICT DO NOTHING
                            elif "INTO swarmh_rsi_genomes" in sql:
                                parent.genomes[str(params[0])] = params
                            elif "INTO swarmh_rsi_verdicts" in sql:
                                parent.verdicts[str(params[0])] = params

                if code != 200:
                    payload = err.encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return

                resp = json.dumps({"rows": [], "rowCount": 0}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    def database_url(self, *, password: str = "s3cr3t_pw_99") -> str:
        return f"postgresql://neondb_owner:{password}@127.0.0.1:{self.port}/neondb?sslmode=disable"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


def _sample_events(run_id: str = "run_sink_1") -> tuple[Event, Event]:
    return (
        Event(
            event_id=EventId("ev_0001"),
            run_id=RunId(run_id),
            seq=1,
            type="run.created",
            timestamp="2026-12-22T10:00:01Z",
            actor=Actor(ActorKind.USER, "albert"),
            payload={"aim": "Fix bug", "approval_mode": "autonomous"},
            phase_id=None,
        ),
        Event(
            event_id=EventId("ev_0002"),
            run_id=RunId(run_id),
            seq=2,
            type="run.terminated",
            timestamp="2026-12-22T10:00:05Z",
            actor=Actor(ActorKind.USER, "albert"),
            payload={"outcome": "accepted", "selected_candidate_id": "c1"},
            phase_id=PhaseId("phase_1"),
        ),
    )


def _sample_summary(run_id: str = "run_sink_1") -> RunTelemetrySummary:
    return RunTelemetrySummary(
        run_id=run_id,
        instance_id="inst:test001",
        working_dir="/tmp/repo",
        repo_fingerprint="abc123",
        task_category="bugfix",
        genome_id="genome:builtin_default_v1",
        environment_fingerprint="env:0123456789abcdef",
        outcome="accepted",
        verified=True,
        passed=True,
        deliverable_score=0.92,
        total_cost_usd=0.03,
        total_tokens=400,
        total_tool_calls=6,
        total_wall_ms=4000,
        stall_count=0,
        escalation_count=0,
        safety_violations=0,
        trajectory_signature="isolated/independent_exploration/truth_wins",
        created_at_ms=1_000,
        finished_at_ms=5_000,
        row_json={"run_id": run_id},
    )


@pytest.fixture
def mock_neon() -> Iterator[MockNeonSqlServer]:
    srv = MockNeonSqlServer()
    yield srv
    srv.close()


@pytest.fixture(params=["fake", "noop", "neon_loopback"])
def make_sink(
    request: pytest.FixtureRequest, mock_neon: MockNeonSqlServer
) -> Iterator[Callable[[], TraceSinkPort]]:
    opened: list[TraceSinkPort] = []

    def _make() -> TraceSinkPort:
        sink: TraceSinkPort
        if request.param == "fake":
            sink = FakeTraceSinkAdapter()
        elif request.param == "noop":
            sink = NoopTraceSinkAdapter()
        else:
            sink = NeonTraceSinkAdapter(mock_neon.database_url(), allow_insecure_local=True)
        opened.append(sink)
        return sink

    yield _make
    for s in opened:
        s.close()


@pytest.mark.contract
def test_trace_sink_conformance_round_trip(make_sink: Callable[[], TraceSinkPort]) -> None:
    sink = make_sink()
    assert isinstance(sink, TraceSinkPort)
    sink.ensure_schema()
    sink.upsert_instance("inst:1", "devbox", 1000)
    events = _sample_events()
    pushed = sink.push_events("run_sink_1", events)
    assert pushed == (0 if sink.sink_id == "noop" else 2)
    # Replaying identical events is idempotent.
    assert sink.push_events("run_sink_1", events) == pushed
    assert sink.push_events("run_sink_1", ()) == 0
    sink.push_run_summary(_sample_summary())
    sink.push_genome(
        genome_id="genome:abcd",
        parent_genome_id=None,
        stage="hypothesis",
        environment_fingerprint="env:1234",
        spec_json='{"schema_version":1}',
        updated_at_ms=2000,
    )
    sink.push_verdict(
        verdict_id="verdict:1",
        genome_id="genome:abcd",
        incumbent_genome_id="genome:builtin_default_v1",
        tier="anchors",
        accepted=True,
        rejection_reason=None,
        pareto_json='{"win":true}',
        created_at_ms=2100,
    )


@pytest.mark.contract
def test_neon_adapter_wire_protocol_headers_params_and_idempotency(
    mock_neon: MockNeonSqlServer,
) -> None:
    db_url = mock_neon.database_url(password="UltraSecretNeonPass42")
    sink = NeonTraceSinkAdapter(db_url, allow_insecure_local=True)
    try:
        sink.ensure_schema()
        assert len(mock_neon.ddl_seen) == len(NEON_DDL_STATEMENTS)
        ddl_req = mock_neon.requests[0]
        assert ddl_req["path"] == "/sql"
        assert ddl_req["headers"]["neon-connection-string"] == db_url
        assert ddl_req["headers"]["content-type"] == "application/json"
        assert ddl_req["headers"]["neon-raw-text-output"] == "false"
        assert ddl_req["headers"]["neon-array-mode"] == "false"
        assert ddl_req["headers"]["neon-batch-isolation-level"] == "RepeatableRead"

        events = _sample_events("run_proto")
        assert sink.push_events("run_proto", events) == 2
        # Replay must not create duplicate rows.
        assert sink.push_events("run_proto", events) == 2
        assert sorted(mock_neon.events) == [("run_proto", 1), ("run_proto", 2)]

        batch_req = mock_neon.requests[1]
        assert "queries" in batch_req["body"]
        assert batch_req["headers"]["neon-batch-isolation-level"] == "RepeatableRead"
        first_stmt = batch_req["body"]["queries"][0]
        assert "$1" in first_stmt["query"] and "$10::jsonb" in first_stmt["query"]
        assert first_stmt["params"][0] == "run_proto"
        assert first_stmt["params"][1] == 1

        sink.push_run_summary(_sample_summary("run_proto"))
        assert "run_proto" in mock_neon.runs
        assert mock_neon.runs["run_proto"][13] == 6  # total_tool_calls

        # Error messages redact the Neon password and full connection string.
        mock_neon.status_code = 503
        mock_neon.error_body = f"upstream failure for {db_url}"
        with pytest.raises(TraceSinkError) as exc_info:
            sink.upsert_instance("inst:1", "host", 9999)
        assert exc_info.value.retryable is True
        assert exc_info.value.status_code == 503
        assert "UltraSecretNeonPass42" not in str(exc_info.value)
        assert "***" in str(exc_info.value)
    finally:
        sink.close()


@pytest.mark.contract
def test_neon_endpoint_parser_enforces_tls_and_strips_default_pg_port() -> None:
    ep, pw = parse_neon_endpoint(
        "postgresql://user:secret@ep-cool-host.us-east-2.aws.neon.tech:5432/neondb?sslmode=require"
    )
    assert ep == "https://ep-cool-host.us-east-2.aws.neon.tech/sql"
    assert pw == "secret"

    with pytest.raises(ValueError, match="non-TLS"):
        parse_neon_endpoint("postgresql://user:secret@127.0.0.1:5432/db?sslmode=disable")

    with pytest.raises(ValueError, match="https://"):
        parse_neon_endpoint(
            "postgresql://user:secret@ep-host.neon.tech/db",
            endpoint_url="http://ep-host.neon.tech/sql",
            allow_insecure_local=True,
        )

    with pytest.raises(ValueError, match="postgresql://"):
        parse_neon_endpoint("https://ep-host.neon.tech/sql")


@pytest.mark.contract
@pytest.mark.skipif(
    not os.environ.get("SWARMH_NEON_DATABASE_URL"),
    reason="SWARMH_NEON_DATABASE_URL not set",
)
def test_live_neon_https_sql_round_trip() -> None:
    sink = NeonTraceSinkAdapter(os.environ["SWARMH_NEON_DATABASE_URL"])
    try:
        sink.ensure_schema()
        sink.upsert_instance("inst:live_smoke", "pytest", 1)
    finally:
        sink.close()
