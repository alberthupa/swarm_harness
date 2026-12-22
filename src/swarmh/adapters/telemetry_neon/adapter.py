"""Zero-dependency stdlib Neon Serverless HTTPS `/sql` trace sink adapters (M12, ADR 0024).

Uses strictly Python standard library (`urllib.request`, `urllib.parse`, `urllib.error`, `ssl`,
`json`) — zero third-party database drivers or HTTP libraries.
"""

from __future__ import annotations

import json
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from typing import Any

from swarmh.adapters.telemetry_neon.schema import (
    NEON_DDL_STATEMENTS,
    UPSERT_EVENT_SQL,
    UPSERT_GENOME_SQL,
    UPSERT_INSTANCE_SQL,
    UPSERT_RUN_SQL,
    UPSERT_VERDICT_SQL,
)
from swarmh.core.domain import (
    Event,
    RunTelemetrySummary,
    TraceSinkError,
    redact_secrets,
)

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})


def parse_neon_endpoint(
    database_url: str,
    *,
    endpoint_url: str | None = None,
    allow_insecure_local: bool = False,
) -> tuple[str, str | None]:
    """Resolve the Neon HTTPS `/sql` endpoint and extract any embedded password for redaction.

    Non-HTTPS endpoints are rejected unless `allow_insecure_local=True` AND the target host
    is loopback (`127.0.0.1`, `localhost`, `::1`), used solely by local mock-server tests.
    """
    raw = database_url.strip()
    if not raw:
        raise ValueError("Neon database URL must be non-empty")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in {"postgres", "postgresql"}:
        msg = (
            f"Neon database URL must use postgresql:// or postgres:// scheme, "
            f"got '{parsed.scheme or '<empty>'}'"
        )
        raise ValueError(msg)
    host = parsed.hostname
    if not host:
        raise ValueError("Neon database URL is missing a hostname")
    password = parsed.password

    if endpoint_url is not None and endpoint_url.strip():
        ep = urllib.parse.urlsplit(endpoint_url.strip())
        if ep.scheme == "https":
            return endpoint_url.strip(), password
        if ep.scheme == "http" and allow_insecure_local and (ep.hostname or "") in _LOOPBACK_HOSTS:
            return endpoint_url.strip(), password
        msg = f"Neon SQL endpoint must use https:// (got '{ep.scheme}://{ep.hostname or ''}')"
        raise ValueError(msg)

    query = urllib.parse.parse_qs(parsed.query)
    sslmode = (query.get("sslmode") or [""])[0].lower()
    if allow_insecure_local and host in _LOOPBACK_HOSTS and sslmode == "disable":
        netloc = f"{host}:{parsed.port}" if parsed.port else host
        return f"http://{netloc}/sql", password

    if sslmode == "disable":
        raise ValueError("Refusing non-TLS Neon endpoint when sslmode=disable")

    # Standard Postgres port 5432 is not used by Neon's HTTPS /sql endpoint (which serves on 443).
    port_part = f":{parsed.port}" if parsed.port and parsed.port != 5432 else ""
    return f"https://{host}{port_part}/sql", password


class NeonTraceSinkAdapter:
    """`TraceSinkPort` speaking Neon Serverless HTTPS `/sql` using Python stdlib only."""

    def __init__(
        self,
        database_url: str,
        *,
        endpoint_url: str | None = None,
        timeout_seconds: float = 10.0,
        allow_insecure_local: bool = False,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self._endpoint_url, self._password = parse_neon_endpoint(
            database_url,
            endpoint_url=endpoint_url,
            allow_insecure_local=allow_insecure_local,
        )
        self._database_url = database_url.strip()
        self._timeout = max(0.5, float(timeout_seconds))
        self._ssl_context = (
            ssl_context
            if ssl_context is not None
            else (
                ssl.create_default_context() if self._endpoint_url.startswith("https://") else None
            )
        )
        self._lock = threading.RLock()
        self._schema_ready = False

    @property
    def sink_id(self) -> str:
        return "neon"

    @property
    def endpoint_url(self) -> str:
        return self._endpoint_url

    def _redact(self, message: str) -> str:
        secrets = [self._database_url]
        if self._password:
            secrets.append(self._password)
        return redact_secrets(message, secrets=secrets)

    def _post(self, payload: Mapping[str, Any], *, batch: bool = False) -> dict[str, Any]:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = {
            "Neon-Connection-String": self._database_url,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Neon-Raw-Text-Output": "false",
            "Neon-Array-Mode": "false",
        }
        if batch:
            headers["Neon-Batch-Isolation-Level"] = "RepeatableRead"
        req = urllib.request.Request(
            self._endpoint_url,
            data=body,
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                req, timeout=self._timeout, context=self._ssl_context
            ) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                status = int(getattr(resp, "status", 200))
        except urllib.error.HTTPError as exc:
            code = int(exc.code)
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace").strip()[:300]
            except Exception:
                detail = str(exc.reason)
            retryable = code >= 500 or code in {408, 429}
            msg = self._redact(f"Neon HTTP {code}: {detail or exc.reason}")
            raise TraceSinkError(msg, retryable=retryable, status_code=code) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            msg = self._redact(f"Neon network error: {type(exc).__name__}: {exc}")
            raise TraceSinkError(msg, retryable=True) from exc

        if status >= 400:
            raise TraceSinkError(
                self._redact(f"Neon HTTP {status}: {raw[:300]}"),
                retryable=status >= 500 or status in {408, 429},
                status_code=status,
            )
        if not raw.strip():
            return {}
        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise TraceSinkError(
                self._redact(f"Neon invalid JSON response: {exc}"), retryable=True
            ) from exc
        return decoded if isinstance(decoded, dict) else {"results": decoded}

    def execute_query(self, query: str, params: Sequence[Any] = ()) -> dict[str, Any]:
        return self._post({"query": query, "params": list(params)}, batch=False)

    def execute_batch(self, statements: Sequence[tuple[str, Sequence[Any]]]) -> dict[str, Any]:
        if not statements:
            return {}
        if len(statements) == 1:
            sql, params = statements[0]
            return self.execute_query(sql, params)
        queries = [{"query": sql, "params": list(params)} for sql, params in statements]
        return self._post({"queries": queries}, batch=True)

    # -- TraceSinkPort ---------------------------------------------------------------------

    def ensure_schema(self) -> None:
        with self._lock:
            if self._schema_ready:
                return
            self.execute_batch([(ddl, ()) for ddl in NEON_DDL_STATEMENTS])
            self._schema_ready = True

    def upsert_instance(self, instance_id: str, host_label: str, updated_at_ms: int) -> None:
        self.execute_query(UPSERT_INSTANCE_SQL, (instance_id, host_label, int(updated_at_ms)))

    def push_events(self, run_id: str, events: Sequence[Event]) -> int:
        if not events:
            return 0
        statements = [
            (
                UPSERT_EVENT_SQL,
                (
                    str(run_id),
                    int(ev.seq),
                    str(ev.event_id),
                    str(ev.type),
                    str(ev.timestamp),
                    str(ev.actor.kind.value),
                    str(ev.actor.id),
                    str(ev.phase_id) if ev.phase_id is not None else None,
                    str(ev.cause) if ev.cause is not None else None,
                    json.dumps(dict(ev.payload), sort_keys=True),
                ),
            )
            for ev in events
        ]
        self.execute_batch(statements)
        return len(events)

    def push_run_summary(self, summary: RunTelemetrySummary) -> None:
        self.execute_query(
            UPSERT_RUN_SQL,
            (
                summary.run_id,
                summary.instance_id,
                summary.working_dir,
                summary.repo_fingerprint,
                summary.task_category,
                summary.genome_id,
                summary.environment_fingerprint,
                summary.outcome,
                bool(summary.verified),
                bool(summary.passed),
                summary.deliverable_score,
                float(summary.total_cost_usd),
                int(summary.total_tokens),
                int(summary.total_tool_calls),
                summary.total_wall_ms,
                int(summary.stall_count),
                int(summary.escalation_count),
                int(summary.safety_violations),
                summary.trajectory_signature,
                int(summary.created_at_ms),
                summary.finished_at_ms,
                json.dumps(dict(summary.row_json), sort_keys=True),
            ),
        )

    def push_genome(
        self,
        *,
        genome_id: str,
        parent_genome_id: str | None,
        stage: str,
        environment_fingerprint: str | None,
        spec_json: str,
        updated_at_ms: int,
    ) -> None:
        self.execute_query(
            UPSERT_GENOME_SQL,
            (
                genome_id,
                parent_genome_id,
                stage,
                environment_fingerprint,
                spec_json,
                int(updated_at_ms),
            ),
        )

    def push_verdict(
        self,
        *,
        verdict_id: str,
        genome_id: str,
        incumbent_genome_id: str | None,
        tier: str,
        accepted: bool,
        rejection_reason: str | None,
        pareto_json: str,
        created_at_ms: int,
    ) -> None:
        self.execute_query(
            UPSERT_VERDICT_SQL,
            (
                verdict_id,
                genome_id,
                incumbent_genome_id,
                tier,
                bool(accepted),
                rejection_reason,
                pareto_json,
                int(created_at_ms),
            ),
        )

    def close(self) -> None:
        return None


class NoopTraceSinkAdapter:
    """Zero-I/O `TraceSinkPort` used when telemetry sync is disabled."""

    @property
    def sink_id(self) -> str:
        return "noop"

    def ensure_schema(self) -> None:
        return None

    def upsert_instance(self, instance_id: str, host_label: str, updated_at_ms: int) -> None:
        del instance_id, host_label, updated_at_ms

    def push_events(self, run_id: str, events: Sequence[Event]) -> int:
        del run_id, events
        return 0

    def push_run_summary(self, summary: RunTelemetrySummary) -> None:
        del summary

    def push_genome(
        self,
        *,
        genome_id: str,
        parent_genome_id: str | None,
        stage: str,
        environment_fingerprint: str | None,
        spec_json: str,
        updated_at_ms: int,
    ) -> None:
        del genome_id, parent_genome_id, stage, environment_fingerprint, spec_json, updated_at_ms

    def push_verdict(
        self,
        *,
        verdict_id: str,
        genome_id: str,
        incumbent_genome_id: str | None,
        tier: str,
        accepted: bool,
        rejection_reason: str | None,
        pareto_json: str,
        created_at_ms: int,
    ) -> None:
        del (
            verdict_id,
            genome_id,
            incumbent_genome_id,
            tier,
            accepted,
            rejection_reason,
            pareto_json,
            created_at_ms,
        )

    def close(self) -> None:
        return None


class FakeTraceSinkAdapter:
    """In-memory `TraceSinkPort` with idempotent upserts and injectable outages for testing."""

    def __init__(self, *, sink_id: str = "fake") -> None:
        self._sink_id = sink_id
        self._lock = threading.RLock()
        self.schema_ensured = 0
        self.instances: dict[str, dict[str, Any]] = {}
        self.runs: dict[str, RunTelemetrySummary] = {}
        self.events: dict[tuple[str, int], dict[str, Any]] = {}
        self.genomes: dict[str, dict[str, Any]] = {}
        self.verdicts: dict[str, dict[str, Any]] = {}
        self.fail_next_calls = 0
        self.fail_message = "simulated HTTP 503 outage"
        self.fail_status_code = 503

    @property
    def sink_id(self) -> str:
        return self._sink_id

    def _maybe_fail(self) -> None:
        if self.fail_next_calls > 0:
            self.fail_next_calls -= 1
            raise TraceSinkError(
                self.fail_message,
                retryable=self.fail_status_code >= 500 or self.fail_status_code == 429,
                status_code=self.fail_status_code,
            )

    def ensure_schema(self) -> None:
        with self._lock:
            self._maybe_fail()
            self.schema_ensured += 1

    def upsert_instance(self, instance_id: str, host_label: str, updated_at_ms: int) -> None:
        with self._lock:
            self._maybe_fail()
            self.instances[instance_id] = {
                "instance_id": instance_id,
                "host_label": host_label,
                "updated_at_ms": updated_at_ms,
            }

    def push_events(self, run_id: str, events: Sequence[Event]) -> int:
        if not events:
            return 0
        with self._lock:
            self._maybe_fail()
            for ev in events:
                key = (str(run_id), int(ev.seq))
                if key not in self.events:
                    self.events[key] = ev.to_dict()
            return len(events)

    def push_run_summary(self, summary: RunTelemetrySummary) -> None:
        with self._lock:
            self._maybe_fail()
            self.runs[summary.run_id] = summary

    def push_genome(
        self,
        *,
        genome_id: str,
        parent_genome_id: str | None,
        stage: str,
        environment_fingerprint: str | None,
        spec_json: str,
        updated_at_ms: int,
    ) -> None:
        with self._lock:
            self._maybe_fail()
            self.genomes[genome_id] = {
                "genome_id": genome_id,
                "parent_genome_id": parent_genome_id,
                "stage": stage,
                "environment_fingerprint": environment_fingerprint,
                "spec_json": spec_json,
                "updated_at_ms": updated_at_ms,
            }

    def push_verdict(
        self,
        *,
        verdict_id: str,
        genome_id: str,
        incumbent_genome_id: str | None,
        tier: str,
        accepted: bool,
        rejection_reason: str | None,
        pareto_json: str,
        created_at_ms: int,
    ) -> None:
        with self._lock:
            self._maybe_fail()
            self.verdicts[verdict_id] = {
                "verdict_id": verdict_id,
                "genome_id": genome_id,
                "incumbent_genome_id": incumbent_genome_id,
                "tier": tier,
                "accepted": accepted,
                "rejection_reason": rejection_reason,
                "pareto_json": pareto_json,
                "created_at_ms": created_at_ms,
            }

    def events_for_run(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [self.events[k] for k in sorted(self.events) if k[0] == run_id]

    def close(self) -> None:
        return None


__all__ = [
    "FakeTraceSinkAdapter",
    "NeonTraceSinkAdapter",
    "NoopTraceSinkAdapter",
    "parse_neon_endpoint",
]
