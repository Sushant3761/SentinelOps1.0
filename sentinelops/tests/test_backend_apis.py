"""Comprehensive tests for Phase A & B backend APIs, processing visibility, and demo isolation."""

import ast
import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import sessionmaker

from sentinelops.config.settings import ApiSecuritySettings
from sentinelops.database.models import Base, Incident
from sentinelops.database.repository import IncidentRepository
from sentinelops.evidence.contracts import CollectedEvidenceDraft, CollectionContext
from sentinelops.evidence.registry import CollectorRegistry
from sentinelops.evidence.service import EvidenceCollectionService
from sentinelops.evidence.settings import EvidenceSettings
from sentinelops.ingestion.api import create_app
from sentinelops.ingestion.security import InProcessRateLimiter
from sentinelops.investigation.gateway import DeterministicFakeGateway
from sentinelops.investigation.service import InvestigationService
from sentinelops.investigation.settings import InvestigationSettings
from sentinelops.queue.dispatcher import OutboxDispatcher
from sentinelops.queue.postgres import PostgresQueue
from sentinelops.web.demo import DEMO_DATA_LABEL, IsolatedDemoStore
from sentinelops.worker import EventWorker

FIXTURE = Path(__file__).parent / "fixtures" / "cloudwatch_alarm.json"
INGEST_KEY = "ingest-backend-key-" + "x" * 32
READ_KEY = "read-backend-key-" + "y" * 32
FAKE_DB_SECRET = "postgresql://user:supersecretpass@internal-db.local/sentinelops"
TEST_URL = os.getenv("SENTINELOPS_TEST_DATABASE_URL", "")


def _prod_settings(**overrides) -> ApiSecuritySettings:
    defaults = {
        "SENTINELOPS_ENV": "production",
        "SENTINELOPS_INGEST_API_KEY": INGEST_KEY,
        "SENTINELOPS_READ_API_KEY": READ_KEY,
        "SENTINELOPS_INGEST_RATE_LIMIT_PER_MINUTE": "50",
        "SENTINELOPS_READ_RATE_LIMIT_PER_MINUTE": "50",
    }
    defaults.update(overrides)
    return ApiSecuritySettings.from_env(defaults)


def _fail_session_factory():
    raise AssertionError("Database session must never be opened for demo or capabilities endpoints")


def _raw_event(event_id: str = "phase-ab-ev-001", alarm_name: str = "api-latency-p99", state: str = "ALARM") -> dict:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    data["id"] = event_id
    data["detail"]["alarmName"] = alarm_name
    data["detail"]["state"]["value"] = state
    return data


def _make_incident_obj(
    *,
    inc_id: UUID | None = None,
    alarm_name: str = "payments-5xx",
    severity: str = "critical",
    status: str = "received",
) -> SimpleNamespace:
    now = datetime(2026, 12, 27, 10, 0, 0, tzinfo=timezone.utc)
    return SimpleNamespace(
        id=inc_id or uuid4(),
        source="aws.cloudwatch",
        source_event_id="ev-123",
        dedupe_key="a" * 64,
        account_id="123456789012",
        region="us-east-1",
        alarm_name=alarm_name,
        resource_ref="arn:aws:cloudwatch:us-east-1:123456789012:alarm:payments-5xx",
        severity=severity,
        status=status,
        version=1,
        opened_at=now,
        updated_at=now,
    )


class _RecordingSession:
    """Fake session recording SQL statements to verify bounds, escaping, and absence of N+1."""

    def __init__(self, *, scalar_values=None, execute_rows=None, execute_first_rows=None):
        self.statements: list[object] = []
        self._scalar_values = list(scalar_values or [])
        self._execute_rows = list(execute_rows or [])
        self._execute_first_rows = list(execute_first_rows or [])

    def scalar(self, stmt):
        self.statements.append(stmt)
        if self._scalar_values:
            return self._scalar_values.pop(0)
        return 0

    def execute(self, stmt):
        self.statements.append(stmt)
        rows = self._execute_rows.pop(0) if self._execute_rows else []
        first = self._execute_first_rows.pop(0) if self._execute_first_rows else None
        return SimpleNamespace(all=lambda: rows, first=lambda: first)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _compile_pg(stmt) -> str:
    return str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": False}))


def test_list_incidents_validates_filters_sorting_and_escapes_like():
    repo = IncidentRepository()

    # Invalid inputs raise ValueError directly in repository.
    with pytest.raises(ValueError, match="sort_by"):
        repo.list_incidents(_RecordingSession(), sort_by="drop_table")
    with pytest.raises(ValueError, match="sort_order"):
        repo.list_incidents(_RecordingSession(), sort_order="sideways")
    with pytest.raises(ValueError, match="status"):
        repo.list_incidents(_RecordingSession(), status="bogus_status")
    with pytest.raises(ValueError, match="severity"):
        repo.list_incidents(_RecordingSession(), severity="extreme")

    # Search escapes % and _ wildcards and executes exactly 2 queries (count + joined page).
    session = _RecordingSession(
        scalar_values=[1],
        execute_rows=[[(_make_incident_obj(alarm_name="100%_cpu"), "accepted", "pending", None)]],
    )
    items, total = repo.list_incidents(
        session,
        limit=10,
        offset=0,
        status="received",
        severity="critical",
        query="100%_cpu\\x",
        sort_by="severity",
        sort_order="desc",
    )
    assert total == 1
    assert len(items) == 1
    assert len(session.statements) == 2

    # Ensure no internal queue payloads/tokens leak in list items.
    forbidden = {"payload", "body", "lease_token", "lease_owner", "last_error"}
    assert forbidden.isdisjoint(items[0].keys())

    page_sql = _compile_pg(session.statements[1])
    assert "LEFT OUTER JOIN event_records" in page_sql
    assert "LEFT OUTER JOIN outbox_messages" in page_sql
    assert "LEFT OUTER JOIN local_queue_messages" in page_sql
    assert "CASE WHEN" in page_sql  # semantic severity ranking
    assert "ORDER BY" in page_sql and "incidents.id DESC" in page_sql
    assert "ESCAPE" in page_sql

    compiled = session.statements[1].compile(dialect=postgresql.dialect())
    like_params = [v for v in compiled.params.values() if isinstance(v, str) and "100" in v]
    assert like_params == ["%100\\%\\_cpu\\\\x%"] * 5

    # Every allowlisted sort_by column compiles cleanly with ascending and descending tie-breaker.
    for sort_by in ("opened_at", "updated_at", "severity", "status", "alarm_name"):
        for sort_order in ("asc", "desc"):
            s = _RecordingSession(scalar_values=[0], execute_rows=[[]])
            repo.list_incidents(s, sort_by=sort_by, sort_order=sort_order)
            sql = _compile_pg(s.statements[1])
            assert f"incidents.id {sort_order.upper()}" in sql


def test_list_incidents_endpoint_pagination_sorting_and_invalid_inputs(monkeypatch):
    import sentinelops.ingestion.api as api_mod

    inc_a = _make_incident_obj(alarm_name="alpha", severity="critical", status="received")
    inc_b = _make_incident_obj(alarm_name="beta", severity="low", status="evidence_ready")
    captured: list[dict] = []

    class _StubRepo:
        def list_incidents(self, _session, **kwargs):
            captured.append(kwargs)
            return [
                {
                    "id": str(inc_a.id),
                    "source": inc_a.source,
                    "source_event_id": inc_a.source_event_id,
                    "deduplication_key": inc_a.dedupe_key,
                    "account_id": inc_a.account_id,
                    "region": inc_a.region,
                    "alarm_name": inc_a.alarm_name,
                    "resource_ref": inc_a.resource_ref,
                    "severity": inc_a.severity,
                    "status": inc_a.status,
                    "version": inc_a.version,
                    "processing_status": "accepted",
                    "outbox_status": "pending",
                    "queue_status": None,
                    "opened_at": inc_a.opened_at.isoformat(),
                    "updated_at": inc_a.updated_at.isoformat(),
                }
            ], 2

    monkeypatch.setattr(api_mod, "IncidentRepository", _StubRepo)
    client = TestClient(create_app(lambda: _RecordingSession(), security_settings=_prod_settings()))
    headers = {"X-API-Key": READ_KEY}

    # Unauthenticated & wrong scope rejected.
    assert client.get("/api/v1/incidents").status_code == 401
    assert client.get("/api/v1/incidents", headers={"X-API-Key": INGEST_KEY}).status_code == 403

    resp = client.get(
        "/api/v1/incidents?limit=1&offset=0&status=received&severity=critical&q=alpha&sort_by=severity&sort_order=desc",
        headers=headers,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["limit"] == 1
    assert body["offset"] == 0
    assert body["total"] == 2
    assert body["count"] == 1
    assert body["has_more"] is True
    assert body["sort_by"] == "severity"
    assert body["sort_order"] == "desc"
    assert len(body["items"]) == 1
    assert captured[-1]["sort_by"] == "severity"
    assert captured[-1]["sort_order"] == "desc"
    assert captured[-1]["status"] == "received"
    assert captured[-1]["severity"] == "critical"

    # Last page sets has_more=False.
    last_page = client.get("/api/v1/incidents?limit=1&offset=1", headers=headers)
    assert last_page.status_code == 200
    assert last_page.json()["has_more"] is False

    # Invalid query params return 422.
    bad_queries = [
        "/api/v1/incidents?limit=0",
        "/api/v1/incidents?limit=101",
        "/api/v1/incidents?offset=-1",
        "/api/v1/incidents?status=not_a_real_status",
        "/api/v1/incidents?severity=catastrophic",
        "/api/v1/incidents?sort_by=dedupe_key",
        "/api/v1/incidents?sort_order=random",
        f"/api/v1/incidents?q={'x' * 129}",
    ]
    for path in bad_queries:
        assert client.get(path, headers=headers).status_code == 422, path
    del inc_b


def test_dashboard_summary_aggregates_real_counts_and_is_bounded():
    repo = IncidentRepository()
    recent_row = (_make_incident_obj(), "processed", "published", "published")
    session = _RecordingSession(
        execute_rows=[
            [
                ("status", "received", 1),
                ("status", "evidence_ready", 2),
                ("severity", "critical", 2),
                ("severity", "low", 1),
                ("outbox", "pending", 1),
                ("outbox", "published", 2),
                ("queue", "published", 2),
                ("event", "accepted", 1),
                ("event", "processed", 2),
                ("evidence_run", "complete", 2),
                ("evidence_item", None, 5),
                ("investigation_run", "completed", 2),
                ("investigation_report", None, 2),
            ],
            [recent_row],  # recent_incidents page (no duplicate COUNT(*))
        ],
    )
    summary = repo.get_dashboard_summary(session, recent_limit=5)
    assert summary["total_incidents"] == 3
    assert summary["by_status"] == {"received": 1, "evidence_ready": 2}
    assert summary["by_severity"] == {"critical": 2, "low": 1}
    assert summary["outbox_by_status"] == {"pending": 1, "published": 2}
    assert summary["queue_by_state"] == {"published": 2}
    assert summary["events_by_processing_status"] == {"accepted": 1, "processed": 2}
    assert summary["evidence_runs_total"] == 2
    assert summary["evidence_runs_by_status"] == {"complete": 2}
    assert summary["evidence_items_total"] == 5
    assert summary["investigation_runs_total"] == 2
    assert summary["investigation_runs_by_status"] == {"completed": 2}
    assert summary["investigation_reports_total"] == 2
    assert len(summary["recent_incidents"]) == 1
    # Consolidated to exactly 2 SQL round trips (1 UNION ALL aggregate + 1 recent page).
    assert len(session.statements) == 2
    agg_sql = _compile_pg(session.statements[0])
    assert "UNION ALL" in agg_sql
    assert "GROUP BY incidents.status" in agg_sql
    assert "GROUP BY incidents.severity" in agg_sql
    assert "NULL::varchar" in agg_sql
    recent_sql = _compile_pg(session.statements[1])
    assert "LEFT OUTER JOIN event_records" in recent_sql
    assert "ORDER BY incidents.opened_at DESC" in recent_sql


def test_dashboard_summary_empty_database():
    repo = IncidentRepository()
    session = _RecordingSession(
        execute_rows=[
            [("evidence_item", None, 0), ("investigation_report", None, 0)],
            [],
        ],
    )
    summary = repo.get_dashboard_summary(session, recent_limit=5)
    assert summary == {
        "total_incidents": 0,
        "by_status": {},
        "by_severity": {},
        "outbox_by_status": {},
        "queue_by_state": {},
        "events_by_processing_status": {},
        "evidence_runs_total": 0,
        "evidence_runs_by_status": {},
        "evidence_items_total": 0,
        "investigation_runs_total": 0,
        "investigation_runs_by_status": {},
        "investigation_reports_total": 0,
        "recent_incidents": [],
    }
    assert len(session.statements) == 2


def test_dashboard_summary_multiple_groups_and_optional_null_relations():
    repo = IncidentRepository()
    inc_no_relations = _make_incident_obj(status="received", severity="unknown")
    session = _RecordingSession(
        execute_rows=[
            [
                ("status", "received", 2),
                ("status", "evidence_partial", 1),
                ("status", "evidence_ready", 3),
                ("status", "evidence_unsupported", 1),
                ("severity", "critical", 3),
                ("severity", "high", 1),
                ("severity", "medium", 1),
                ("severity", "low", 1),
                ("severity", "unknown", 1),
                ("outbox", "pending", 2),
                ("outbox", "published", 5),
                ("event", "accepted", 2),
                ("event", "processed", 5),
                ("evidence_run", "complete", 3),
                ("evidence_run", "partial", 1),
                ("evidence_run", "unsupported", 1),
                ("evidence_item", None, 9),
                ("investigation_run", "completed", 2),
                ("investigation_run", "completed_limited", 1),
                ("investigation_report", None, 3),
            ],
            [(inc_no_relations, None, None, None)],
        ],
    )
    summary = repo.get_dashboard_summary(session, recent_limit=50)
    assert summary["total_incidents"] == 7
    assert summary["by_status"]["evidence_partial"] == 1
    assert summary["by_severity"]["critical"] == 3
    assert summary["queue_by_state"] == {}
    assert summary["evidence_runs_total"] == 5
    assert summary["evidence_items_total"] == 9
    assert summary["investigation_runs_total"] == 3
    assert summary["investigation_reports_total"] == 3
    assert summary["recent_incidents"][0]["processing_status"] is None
    assert summary["recent_incidents"][0]["outbox_status"] is None
    assert summary["recent_incidents"][0]["queue_status"] is None
    assert len(session.statements) == 2
    assert session.statements[1].compile().params["param_1"] == 20  # clamped to <= 20


def test_list_incidents_include_total_false_skips_count_query():
    repo = IncidentRepository()
    session = _RecordingSession(execute_rows=[[(_make_incident_obj(), "accepted", "pending", None)]])
    items, total = repo.list_incidents(session, limit=5, offset=0, include_total=False)
    assert len(items) == 1
    assert total == 0
    assert len(session.statements) == 1
    assert "count(" not in _compile_pg(session.statements[0]).lower()


def test_dashboard_summary_auth_and_validation():
    client = TestClient(create_app(lambda: _RecordingSession(), security_settings=_prod_settings()))
    assert client.get("/api/v1/dashboard/summary").status_code == 401
    assert client.get("/api/v1/dashboard/summary", headers={"X-API-Key": INGEST_KEY}).status_code == 403
    assert client.get("/api/v1/dashboard/summary?recent_limit=0", headers={"X-API-Key": READ_KEY}).status_code == 422
    assert client.get("/api/v1/dashboard/summary?recent_limit=21", headers={"X-API-Key": READ_KEY}).status_code == 422


def test_capabilities_endpoint_reflects_backends_and_never_leaks_secrets(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", FAKE_DB_SECRET)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-super-secret-value")
    monkeypatch.setenv("SENTINELOPS_EVIDENCE_BACKEND", "disabled")
    monkeypatch.setenv("SENTINELOPS_INVESTIGATION_BACKEND", "disabled")
    monkeypatch.setenv("SENTINELOPS_QUEUE_BACKEND", "postgres")

    client = TestClient(create_app(_fail_session_factory, security_settings=_prod_settings()))
    resp = client.get("/api/system/capabilities")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    assert "default-src 'none'" in resp.headers["content-security-policy"]
    body = resp.json()
    assert body["incident_management_enabled"] is True
    assert body["event_ingestion_enabled"] is True
    assert body["evidence_collection_enabled"] is False
    assert body["investigation_enabled"] is False
    assert body["background_processing_enabled"] is False
    assert body["demo_mode_enabled"] is True
    assert body["auth_enabled"] is True
    assert body["rate_limit_enabled"] is True
    assert body["investigation_is_real_llm"] is False
    assert body["embedded_worker_enabled"] is False

    for secret in (INGEST_KEY, READ_KEY, FAKE_DB_SECRET, "supersecretpass", "aws-super-secret-value"):
        assert secret not in resp.text

    # Enabled flags reflect allowlisted env values; invalid values fall back safely.
    monkeypatch.setenv("SENTINELOPS_EVIDENCE_BACKEND", "aws")
    monkeypatch.setenv("SENTINELOPS_INVESTIGATION_BACKEND", "fake")
    monkeypatch.setenv("SENTINELOPS_QUEUE_BACKEND", "sqs")
    enabled = client.get("/api/system/capabilities").json()
    assert enabled["evidence_collection_enabled"] is True
    assert enabled["evidence_backend"] == "aws"
    assert enabled["investigation_enabled"] is True
    assert enabled["investigation_backend"] == "fake"
    assert enabled["investigation_is_real_llm"] is False
    assert enabled["queue_backend"] == "sqs"

    monkeypatch.setenv("SENTINELOPS_EVIDENCE_BACKEND", "secret-provider")
    monkeypatch.setenv("SENTINELOPS_INVESTIGATION_BACKEND", "openai")
    monkeypatch.setenv("SENTINELOPS_QUEUE_BACKEND", "redis")
    fallback = client.get("/api/system/capabilities").json()
    assert fallback["evidence_backend"] == "disabled"
    assert fallback["investigation_backend"] == "disabled"
    assert fallback["queue_backend"] == "postgres"
    assert "secret-provider" not in json.dumps(fallback)
    assert "openai" not in json.dumps(fallback)


def test_incident_detail_exposes_safe_processing_visibility(monkeypatch):
    import sentinelops.ingestion.api as api_mod

    inc = _make_incident_obj(status="evidence_ready")
    run_obj = SimpleNamespace(
        id=uuid4(),
        status="complete",
        requested_collectors=3,
        succeeded_collectors=3,
        failed_collectors=0,
        attempts=1,
        started_at=inc.opened_at,
        completed_at=inc.updated_at,
        error_summary=None,
    )

    class _StubEvidenceRepo:
        def get_incident(self, _session, incident_id):
            if incident_id == inc.id:
                return inc, run_obj
            return None, None

    class _StubIncidentRepo:
        def get_incident_operational_summary(self, _session, _incident):
            return {
                "processing_status": "processed",
                "outbox_status": "published",
                "queue_status": "published",
                "evidence_item_count": 3,
                "latest_investigation_status": "completed",
                "has_investigation_report": True,
            }

    monkeypatch.setattr(api_mod, "EvidenceRepository", _StubEvidenceRepo)
    monkeypatch.setattr(api_mod, "IncidentRepository", _StubIncidentRepo)
    monkeypatch.setenv("SENTINELOPS_EVIDENCE_BACKEND", "disabled")
    monkeypatch.setenv("SENTINELOPS_INVESTIGATION_BACKEND", "fake")

    client = TestClient(create_app(lambda: _RecordingSession(), security_settings=_prod_settings()))
    headers = {"X-API-Key": READ_KEY}

    resp = client.get(f"/api/v1/incidents/{inc.id}", headers=headers)
    assert resp.status_code == 200
    body = resp.json()

    # Backward-compatible top-level fields preserved.
    assert body["id"] == str(inc.id)
    assert body["status"] == "evidence_ready"
    assert body["processing_status"] == "processed"
    assert body["outbox_status"] == "published"
    assert body["queue_status"] == "published"
    assert body["latest_evidence_run"]["status"] == "complete"

    # New structured processing visibility object.
    proc = body["processing"]
    assert proc["event_status"] == "processed"
    assert proc["outbox_status"] == "published"
    assert proc["queue_status"] == "published"
    assert proc["evidence_collection_available"] is False
    assert proc["evidence_collection_status"] == "complete"
    assert proc["evidence_item_count"] == 3
    assert proc["investigation_available"] is True
    assert proc["investigation_status"] == "completed"
    assert proc["has_investigation_report"] is True

    # Never exposes internal queue payloads/tokens/errors.
    for forbidden in ("payload", "body", "lease_token", "lease_owner", "last_error"):
        assert forbidden not in body
        assert forbidden not in proc

    # Invalid UUID returns 422; unknown UUID returns 404.
    assert client.get("/api/v1/incidents/not-a-uuid", headers=headers).status_code == 422
    assert client.get(f"/api/v1/incidents/{uuid4()}", headers=headers).status_code == 404


def test_get_processing_state_uses_single_joined_query():
    repo = IncidentRepository()
    inc = _make_incident_obj()
    session = _RecordingSession(execute_first_rows=[("processed", "published", "published")])
    result = repo.get_processing_state(session, inc)
    assert result == ("processed", "published", "published")
    assert len(session.statements) == 1
    sql = _compile_pg(session.statements[0])
    assert "LEFT OUTER JOIN event_records" in sql
    assert "LEFT OUTER JOIN outbox_messages" in sql
    assert "LEFT OUTER JOIN local_queue_messages" in sql


def test_demo_module_has_zero_db_aws_or_worker_imports():
    demo_path = Path(__file__).resolve().parent.parent / "web" / "demo.py"
    tree = ast.parse(demo_path.read_text(encoding="utf-8"))
    forbidden_roots = {"sqlalchemy", "psycopg", "boto3", "botocore", "subprocess"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root not in forbidden_roots, f"forbidden import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            assert root not in forbidden_roots, f"forbidden import: {node.module}"
            assert "database" not in node.module
            assert "queue" not in node.module


def test_demo_endpoints_label_data_support_sorting_and_stay_isolated():
    client = TestClient(create_app(_fail_session_factory, security_settings=_prod_settings()))

    # Unauthenticated access succeeds even in strict production mode.
    summary = client.get("/api/demo/summary")
    assert summary.status_code == 200
    sdata = summary.json()
    assert sdata["is_demo"] is True
    assert sdata["data_label"] == DEMO_DATA_LABEL
    assert sdata["total_incidents"] == 5
    assert sdata["evidence_runs_total"] == 4
    assert sdata["evidence_items_total"] == 5
    assert sdata["investigation_runs_total"] == 2
    assert sdata["investigation_reports_total"] == 2
    assert sdata["recent_incidents"][0]["data_label"] == DEMO_DATA_LABEL

    # Semantic severity sorting & pagination metadata.
    by_sev = client.get("/api/demo/incidents?sort_by=severity&sort_order=desc&limit=3")
    assert by_sev.status_code == 200
    bdata = by_sev.json()
    assert bdata["data_label"] == DEMO_DATA_LABEL
    assert bdata["has_more"] is True
    assert bdata["sort_by"] == "severity"
    assert bdata["sort_order"] == "desc"
    assert [i["severity"] for i in bdata["items"]] == ["critical", "critical", "critical"]

    asc_sev = client.get("/api/demo/incidents?sort_by=severity&sort_order=asc&limit=2")
    assert [i["severity"] for i in asc_sev.json()["items"]] == ["unknown", "low"]

    # Invalid demo query params return 422.
    for path in (
        "/api/demo/incidents?status=bogus",
        "/api/demo/incidents?severity=bogus",
        "/api/demo/incidents?sort_by=bogus",
        "/api/demo/incidents?sort_order=bogus",
        "/api/demo/incidents?limit=51",
        "/api/demo/incidents?offset=-1",
    ):
        assert client.get(path).status_code == 422, path

    # Seed detail, evidence, and investigation all carry DEMO DATA label and processing block.
    seed_id = "11111111-demo-4000-8000-000000000001"
    detail = client.get(f"/api/demo/incidents/{seed_id}").json()
    assert detail["data_label"] == DEMO_DATA_LABEL
    assert detail["processing"]["simulated"] is True
    assert detail["processing"]["evidence_item_count"] == 3
    assert detail["processing"]["has_investigation_report"] is True

    assert client.get(f"/api/demo/incidents/{seed_id}/evidence").json()["data_label"] == DEMO_DATA_LABEL
    assert client.get(f"/api/demo/incidents/{seed_id}/investigation").json()["data_label"] == DEMO_DATA_LABEL
    assert client.get(f"/api/demo/incidents/{seed_id}/investigations").json()["data_label"] == DEMO_DATA_LABEL

    # Demo ingest labels accepted and duplicate responses.
    ev = _raw_event("demo-label-check-001", "demo-latency-check")
    r1 = client.post("/api/demo/events/cloudwatch", json=ev).json()
    r2 = client.post("/api/demo/events/cloudwatch", json=ev).json()
    assert r1["data_label"] == DEMO_DATA_LABEL and r1["status"] == "accepted"
    assert r2["data_label"] == DEMO_DATA_LABEL and r2["status"] == "duplicate"
    assert r1["incident_id"] == r2["incident_id"]

    # Secrets never appear in demo responses.
    combined = json.dumps([sdata, bdata, detail, r1, r2])
    assert INGEST_KEY not in combined
    assert READ_KEY not in combined

    # Direct store validation rejects invalid filter/sort args.
    store = IsolatedDemoStore()
    with pytest.raises(ValueError):
        store.list_incidents(sort_by="invalid")
    with pytest.raises(ValueError):
        store.list_incidents(status="invalid")


def test_demo_and_capabilities_rate_limiting_respects_trust_proxy_headers():
    async def _call(app, path: str, headers: list[tuple[bytes, bytes]], client=("10.0.0.1", 5000)):
        sent = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(msg):
            sent.append(msg)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "https",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": headers,
            "client": client,
            "server": ("testserver", 443),
        }
        await app(scope, receive, send)
        start = next(m for m in sent if m["type"] == "http.response.start")
        return start["status"], {k.decode().lower(): v.decode() for k, v in start["headers"]}

    limiter = InProcessRateLimiter(window_seconds=60.0)
    settings = _prod_settings(SENTINELOPS_TRUST_PROXY_HEADERS="true")
    app = create_app(_fail_session_factory, security_settings=settings, rate_limiter=limiter)

    # Different right-most X-Forwarded-For IPs get independent demo_read buckets.
    s1, h1 = asyncio.run(_call(app, "/api/system/capabilities", [(b"x-forwarded-for", b"203.0.113.10")]))
    s2, h2 = asyncio.run(_call(app, "/api/demo/summary", [(b"x-forwarded-for", b"203.0.113.10")]))
    s3, h3 = asyncio.run(_call(app, "/api/demo/summary", [(b"x-forwarded-for", b"203.0.113.20")]))
    assert s1 == s2 == s3 == 200
    assert h1["x-ratelimit-remaining"] == "119"
    assert h2["x-ratelimit-remaining"] == "118"
    assert h3["x-ratelimit-remaining"] == "119"


@pytest.mark.skipif(
    not TEST_URL.startswith("postgresql+psycopg://"),
    reason="dedicated PostgreSQL test database not configured",
)
def test_postgres_phase_ab_sorting_aggregates_processing_and_demo_isolation(monkeypatch):
    monkeypatch.setenv("SENTINELOPS_EVIDENCE_BACKEND", "disabled")
    monkeypatch.setenv("SENTINELOPS_INVESTIGATION_BACKEND", "fake")
    engine = create_engine(TEST_URL, pool_pre_ping=True)
    if "test" not in (engine.url.database or "").lower():
        pytest.fail("SENTINELOPS_TEST_DATABASE_URL database name must contain 'test'")
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    try:
        client = TestClient(create_app(sessions, security_settings=_prod_settings()))
        ingest_headers = {"X-API-Key": INGEST_KEY}
        read_headers = {"X-API-Key": READ_KEY}

        # Demo ingest must never touch PostgreSQL.
        assert client.post("/api/demo/events/cloudwatch", json=_raw_event("demo-pg-iso-1")).status_code == 200
        with sessions() as s:
            assert s.scalar(select(func.count(Incident.id))) == 0

        # Ingest three events with ALARM, OK, INSUFFICIENT_DATA severities.
        id_crit = client.post(
            "/api/v1/events/cloudwatch",
            json=_raw_event("pg-ev-crit", "z-alarm", "ALARM"),
            headers=ingest_headers,
        ).json()["incident_id"]
        client.post(
            "/api/v1/events/cloudwatch",
            json=_raw_event("pg-ev-low", "a-alarm", "OK"),
            headers=ingest_headers,
        )
        client.post(
            "/api/v1/events/cloudwatch",
            json=_raw_event("pg-ev-unk", "m-alarm", "INSUFFICIENT_DATA"),
            headers=ingest_headers,
        )

        # Sorting by semantic severity and alarm_name works cleanly.
        sev_desc = client.get("/api/v1/incidents?sort_by=severity&sort_order=desc", headers=read_headers).json()
        assert [i["severity"] for i in sev_desc["items"]] == ["critical", "low", "unknown"]
        name_asc = client.get("/api/v1/incidents?sort_by=alarm_name&sort_order=asc", headers=read_headers).json()
        assert [i["alarm_name"] for i in name_asc["items"]] == ["a-alarm", "m-alarm", "z-alarm"]

        # Process events with fake collector + fake investigation gateway.
        class _StaticCollector:
            collector_id = "aws.cloudwatch.alarm_metadata"
            version = "1.0"
            evidence_type = "alarm_metadata"
            provider = "aws"

            def supports(self, _ctx: CollectionContext) -> bool:
                return True

            def collect(self, ctx: CollectionContext, _limits):
                return [
                    CollectedEvidenceDraft(
                        evidence_type="alarm_metadata",
                        provider="aws",
                        collector_id=self.collector_id,
                        collector_version=self.version,
                        resource_ref=ctx.resource_ref,
                        status="collected",
                        payload={"alarm": ctx.alarm_name},
                    )
                ]

        registry = CollectorRegistry(("aws.cloudwatch.alarm_metadata",))
        registry.register(_StaticCollector())
        queue = PostgresQueue(sessions, owner="test-worker")
        dispatcher = OutboxDispatcher(sessions, queue, owner="test-dispatcher")
        ev_service = EvidenceCollectionService(
            sessions,
            registry,
            EvidenceSettings.from_env(
                {
                    "SENTINELOPS_EVIDENCE_BACKEND": "aws",
                    "SENTINELOPS_ENABLED_COLLECTORS": "aws.cloudwatch.alarm_metadata",
                }
            ),
        )
        inv_service = InvestigationService(
            sessions,
            DeterministicFakeGateway(),
            InvestigationSettings.from_env({"SENTINELOPS_INVESTIGATION_BACKEND": "fake"}),
        )
        worker = EventWorker(sessions, queue, evidence_service=ev_service, investigation_service=inv_service)
        while dispatcher.dispatch_one():
            pass
        while worker.process_one(0):
            pass

        detail = client.get(f"/api/v1/incidents/{id_crit}", headers=read_headers).json()
        assert detail["processing"]["event_status"] == "processed"
        assert detail["processing"]["outbox_status"] == "published"
        assert detail["processing"]["queue_status"] == "published"
        assert detail["processing"]["evidence_collection_available"] is False
        assert detail["processing"]["evidence_collection_status"] == "complete"
        assert detail["processing"]["evidence_item_count"] == 1
        assert detail["processing"]["investigation_available"] is True
        assert detail["processing"]["investigation_status"] == "completed"
        assert detail["processing"]["has_investigation_report"] is True

        # Verify P2 query counts against real PostgreSQL rows (excluding any pool_pre_ping SELECT 1).
        from sqlalchemy import event

        executed_sql: list[str] = []

        def _capture(_conn, _cursor, statement, _params, _ctx, _executemany):
            if statement.strip().upper() != "SELECT 1":
                executed_sql.append(statement)

        event.listen(engine, "before_cursor_execute", _capture)
        try:
            for path, expected_count in (
                (f"/api/v1/incidents/{id_crit}/evidence", 2),
                (f"/api/v1/incidents/{id_crit}/investigations", 2),
                (f"/api/v1/incidents/{id_crit}/investigation", 4),
            ):
                executed_sql.clear()
                sub_resp = client.get(path, headers=read_headers)
                assert sub_resp.status_code == 200, path
                assert len(executed_sql) == expected_count, (path, executed_sql)
                assert all("evidence_collection_runs" not in q for q in executed_sql), (path, executed_sql)

                executed_sql.clear()
                r404 = client.get(path.replace(id_crit, str(uuid4())), headers=read_headers)
                assert r404.status_code == 404, path
                assert len(executed_sql) == 1, (path, executed_sql)

            # Verify P3 dashboard summary executes exactly 2 SQL round trips on PostgreSQL.
            executed_sql.clear()
            summary = client.get("/api/v1/dashboard/summary", headers=read_headers).json()
            assert len(executed_sql) == 2, executed_sql
            assert "UNION ALL" in executed_sql[0]
        finally:
            event.remove(engine, "before_cursor_execute", _capture)

        assert summary["total_incidents"] == 3
        assert summary["by_status"] == {"evidence_ready": 3}
        assert summary["by_severity"] == {"critical": 1, "low": 1, "unknown": 1}
        assert summary["outbox_by_status"] == {"published": 3}
        assert summary["queue_by_state"] == {"published": 3}
        assert summary["events_by_processing_status"] == {"processed": 3}
        assert summary["evidence_runs_total"] == 3
        assert summary["evidence_runs_by_status"] == {"complete": 3}
        assert summary["evidence_items_total"] == 3
        assert summary["investigation_runs_total"] == 3
        assert summary["investigation_runs_by_status"] == {"completed": 3}
        assert summary["investigation_reports_total"] == 3

        # Verify transaction rollback leaves persisted count unchanged.
        with sessions() as tx_session:
            tx_session.add(
                Incident(
                    source="aws.cloudwatch",
                    source_event_id="rollback-only-ev",
                    dedupe_key="r" * 64,
                    account_id="123456789012",
                    region="us-east-1",
                    alarm_name="rollback-alarm",
                    resource_ref="arn:aws:cloudwatch:us-east-1:123456789012:alarm:rollback-alarm",
                    severity="low",
                )
            )
            tx_session.flush()
            assert tx_session.scalar(select(func.count(Incident.id))) == 4
            tx_session.rollback()
            assert tx_session.scalar(select(func.count(Incident.id))) == 3
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()


def test_incident_subresource_endpoints_skip_latest_run_lookup():
    inc_id = uuid4()
    run_id = uuid4()
    report_id = uuid4()
    now = datetime.now(timezone.utc)
    inv_run = SimpleNamespace(
        id=run_id,
        incident_id=inc_id,
        evidence_run_id=None,
        idempotency_key="p2-test-key",
        evidence_completeness="complete",
        status="completed",
        provider_id="fake",
        model_id="fake-deterministic-v1",
        prompt_version="1",
        schema_version="1",
        attempts=1,
        validation_attempts=1,
        prompt_bytes=10,
        response_bytes=10,
        latency_ms=5,
        error_code=None,
        error_summary=None,
        started_at=now,
        completed_at=now,
        created_at=now,
        updated_at=now,
    )
    inv_report = SimpleNamespace(
        id=report_id,
        run_id=run_id,
        incident_id=inc_id,
        summary="summary",
        overall_confidence="high",
        report_json={},
        report_hash="h" * 64,
        cited_evidence_ids=[],
        grounding_status="verified",
        schema_version="1",
        created_at=now,
    )

    class _CountingSession:
        def __init__(self, *, exists: bool) -> None:
            self.exists = exists
            self.sqls: list[str] = []

        def get(self, model, _pk):
            self.sqls.append(f"GET {model.__tablename__}")
            return None

        def scalar(self, stmt):
            sql = _compile_pg(stmt)
            self.sqls.append(sql)
            if "SELECT incidents.id" in sql:
                return inc_id if self.exists else None
            if "FROM investigation_runs" in sql:
                return inv_run
            if "FROM investigation_reports" in sql:
                return inv_report
            return None

        def scalars(self, stmt):
            self.sqls.append(_compile_pg(stmt))
            return SimpleNamespace(all=lambda: [])

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    headers = {"X-API-Key": READ_KEY}
    settings = _prod_settings()
    expectations = [
        (f"/api/v1/incidents/{inc_id}/evidence", 2),
        (f"/api/v1/incidents/{inc_id}/investigations", 2),
        (f"/api/v1/incidents/{inc_id}/investigation", 4),
    ]
    for path, expected_queries in expectations:
        session = _CountingSession(exists=True)
        client = TestClient(create_app(lambda s=session: s, security_settings=settings))
        resp = client.get(path, headers=headers)
        assert resp.status_code == 200, path
        assert len(session.sqls) == expected_queries, (path, session.sqls)
        assert "SELECT incidents.id" in session.sqls[0]
        assert all("evidence_collection_runs" not in q for q in session.sqls), (path, session.sqls)

        missing = _CountingSession(exists=False)
        client_404 = TestClient(create_app(lambda s=missing: s, security_settings=settings))
        r404 = client_404.get(path, headers=headers)
        assert r404.status_code == 404, path
        assert len(missing.sqls) == 1, (path, missing.sqls)
        assert "SELECT incidents.id" in missing.sqls[0]

        # Auth still enforced before any DB lookup.
        unauth_session = _CountingSession(exists=True)
        client_unauth = TestClient(create_app(lambda s=unauth_session: s, security_settings=settings))
        r401 = client_unauth.get(path)
        assert r401.status_code == 401, path
        assert unauth_session.sqls == []
