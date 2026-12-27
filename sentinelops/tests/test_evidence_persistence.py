import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from sentinelops.config.settings import ApiSecuritySettings
from sentinelops.database.models import (
    AuditEvent,
    Base,
    EventRecord,
    EvidenceCollectionRun,
    EvidenceItem,
    Incident,
)
from sentinelops.evidence.collectors.cloudwatch_alarm import build_default_cloudwatch_collectors
from sentinelops.evidence.contracts import (
    CollectionLimits,
    NormalizedEvidenceItem,
    canonical_payload_hash,
)
from sentinelops.evidence.registry import CollectorRegistry
from sentinelops.evidence.repository import EvidenceRepository
from sentinelops.evidence.service import EvidenceCollectionService
from sentinelops.evidence.settings import EvidenceSettings
from sentinelops.ingestion.api import create_app
from sentinelops.queue.dispatcher import OutboxDispatcher
from sentinelops.queue.postgres import PostgresQueue
from sentinelops.worker import EventWorker

FIXTURE = Path(__file__).parent / "fixtures" / "cloudwatch_alarm.json"
TEST_URL = os.getenv("SENTINELOPS_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not TEST_URL.startswith("postgresql+psycopg://"),
    reason="dedicated PostgreSQL test database not configured",
)


@pytest.fixture
def database():
    engine = create_engine(TEST_URL, pool_pre_ping=True)
    database_name = engine.url.database or ""
    if "test" not in database_name.lower():
        pytest.fail("SENTINELOPS_TEST_DATABASE_URL database name must contain 'test'")
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield engine, sessionmaker(engine, expire_on_commit=False)
    Base.metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture
def raw_event():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


class _FakeClientError(Exception):
    def __init__(self, code: str, message: str, status_code: int):
        super().__init__(message)
        self.response = {
            "Error": {"Code": code, "Message": message},
            "ResponseMetadata": {"HTTPStatusCode": status_code, "RequestId": "req-err"},
        }


class _ScriptedCloudWatch:
    def __init__(self, *, describe_seq, metrics_seq, history_seq):
        self.describe_seq = list(describe_seq)
        self.metrics_seq = list(metrics_seq)
        self.history_seq = list(history_seq)
        self.calls = {"describe_alarms": 0, "get_metric_data": 0, "describe_alarm_history": 0}

    def _next(self, name, seq):
        self.calls[name] += 1
        item = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(item, Exception):
            raise item
        return item

    def describe_alarms(self, **_kwargs):
        return self._next("describe_alarms", self.describe_seq)

    def get_metric_data(self, **_kwargs):
        return self._next("get_metric_data", self.metrics_seq)

    def describe_alarm_history(self, **_kwargs):
        return self._next("describe_alarm_history", self.history_seq)


def _alarm_response(raw_event, *, description="5xx rate alarm", reason="Threshold crossed"):
    return {
        "MetricAlarms": [
            {
                "AlarmName": raw_event["detail"]["alarmName"],
                "AlarmArn": raw_event["resources"][0],
                "AlarmDescription": description,
                "StateValue": "ALARM",
                "StateReason": reason,
                "Namespace": "AWS/ApplicationELB",
                "MetricName": "HTTPCode_Target_5XX_Count",
                "Dimensions": [{"Name": "LoadBalancer", "Value": "app/pay/123"}],
                "Statistic": "Sum",
                "Period": 60,
                "Threshold": 3.0,
                "ComparisonOperator": "GreaterThanThreshold",
                "EvaluationPeriods": 2,
            }
        ],
        "ResponseMetadata": {"RequestId": "req-desc"},
    }


def _metrics_response():
    ts = datetime(2026, 11, 3, 14, 30, 0, tzinfo=timezone.utc)
    return {
        "MetricDataResults": [{"Timestamps": [ts], "Values": [9.5]}],
        "ResponseMetadata": {"RequestId": "req-metric"},
    }


def _history_response():
    ts = datetime(2026, 11, 3, 14, 32, 0, tzinfo=timezone.utc)
    return {
        "AlarmHistoryItems": [
            {"Timestamp": ts, "HistoryItemType": "StateUpdate", "HistorySummary": "OK -> ALARM"}
        ],
        "ResponseMetadata": {"RequestId": "req-hist"},
    }


def _make_service(factory, cw_client, **setting_overrides):
    cfg = EvidenceSettings.from_env({"SENTINELOPS_EVIDENCE_BACKEND": "aws", **setting_overrides})
    reg = CollectorRegistry(enabled_collector_ids=cfg.enabled_collectors)
    for col in build_default_cloudwatch_collectors(client=cw_client, region=cfg.region):
        reg.register(col)
    return EvidenceCollectionService(factory, reg, cfg)


def test_evidence_end_to_end_cloudwatch_to_evidence_ready_and_api(database, raw_event):
    _, factory = database
    client = TestClient(create_app(factory, security_settings=ApiSecuritySettings.for_testing()))
    cw = _ScriptedCloudWatch(
        describe_seq=[_alarm_response(raw_event)],
        metrics_seq=[_metrics_response()],
        history_seq=[_history_response()],
    )
    service = _make_service(factory, cw)

    ingest = client.post("/api/v1/events/cloudwatch", json=raw_event)
    assert ingest.status_code == 200
    incident_id = ingest.json()["incident_id"]

    queue = PostgresQueue(factory, lease_seconds=60, max_attempts=3)
    dispatcher = OutboxDispatcher(factory, queue, lease_seconds=60, max_attempts=3)
    worker = EventWorker(factory, queue, max_attempts=3, evidence_service=service)

    assert dispatcher.dispatch_one() is True
    assert worker.process_one() is True
    assert worker.process_one() is False

    inc_resp = client.get(f"/api/v1/incidents/{incident_id}")
    assert inc_resp.status_code == 200
    inc_body = inc_resp.json()
    assert inc_body["status"] == "evidence_ready"
    assert inc_body["latest_evidence_run"]["status"] == "complete"
    assert inc_body["latest_evidence_run"]["succeeded_collectors"] == 3
    assert inc_body["latest_evidence_run"]["failed_collectors"] == 0

    ev_resp = client.get(f"/api/v1/incidents/{incident_id}/evidence")
    assert ev_resp.status_code == 200
    ev_body = ev_resp.json()
    assert ev_body["count"] == 3
    assert {item["evidence_type"] for item in ev_body["items"]} == {
        "alarm_metadata",
        "metric_observations",
        "alarm_history",
    }

    assert client.get("/health").status_code == 200
    assert client.get("/health/ready").status_code == 200
    assert client.get("/health/live").status_code == 200

    with factory() as session:
        audit_actions = [
            row.action for row in session.scalars(select(AuditEvent)).all()
        ]
        assert "evidence.collection_started" in audit_actions
        assert "evidence.collection_completed" in audit_actions
        event_row = session.scalar(select(EventRecord))
        assert event_row.processing_status == "processed"


def test_evidence_duplicate_delivery_is_idempotent(database, raw_event):
    _, factory = database
    client = TestClient(create_app(factory, security_settings=ApiSecuritySettings.for_testing()))
    key = client.post("/api/v1/events/cloudwatch", json=raw_event).json()["deduplication_key"]

    cw = _ScriptedCloudWatch(
        describe_seq=[_alarm_response(raw_event)],
        metrics_seq=[_metrics_response()],
        history_seq=[_history_response()],
    )
    service = _make_service(factory, cw)

    first = service.collect_for_event(
        dedupe_key=key, event_id=raw_event["id"], correlation_id="c1", can_retry=True
    )
    second = service.collect_for_event(
        dedupe_key=key, event_id=raw_event["id"], correlation_id="c2", can_retry=True
    )

    assert first.run_status == "complete"
    assert second.run_status == "complete"
    assert second.should_retry is False
    # Duplicate delivery must not re-call AWS APIs.
    assert cw.calls == {"describe_alarms": 1, "get_metric_data": 1, "describe_alarm_history": 1}
    with factory() as session:
        assert len(session.scalars(select(EvidenceCollectionRun)).all()) == 1
        assert len(session.scalars(select(EvidenceItem)).all()) == 3


def test_evidence_partial_retry_preserves_succeeded_items_and_skips_them(database, raw_event):
    _, factory = database
    client = TestClient(create_app(factory, security_settings=ApiSecuritySettings.for_testing()))
    key = client.post("/api/v1/events/cloudwatch", json=raw_event).json()["deduplication_key"]

    cw = _ScriptedCloudWatch(
        describe_seq=[_alarm_response(raw_event)],
        metrics_seq=[_metrics_response()],
        history_seq=[_FakeClientError("Throttling", "slow down", 429), _history_response()],
    )
    service = _make_service(factory, cw)

    attempt1 = service.collect_for_event(
        dedupe_key=key, event_id=raw_event["id"], correlation_id="c1", can_retry=True
    )
    assert attempt1.run_status == "partial"
    assert attempt1.should_retry is True
    with factory() as session:
        assert session.scalar(select(Incident)).status == "collecting_evidence"
        assert session.scalar(select(EventRecord)).processing_status == "accepted"

    attempt2 = service.collect_for_event(
        dedupe_key=key, event_id=raw_event["id"], correlation_id="c2", can_retry=True
    )
    assert attempt2.run_status == "complete"
    assert attempt2.incident_status == "evidence_ready"
    assert attempt2.should_retry is False
    # Metadata and metrics must NOT be re-fetched on retry.
    assert cw.calls == {"describe_alarms": 1, "get_metric_data": 1, "describe_alarm_history": 2}
    with factory() as session:
        items = session.scalars(select(EvidenceItem)).all()
        assert len(items) == 3
        assert all(i.status == "collected" for i in items)


def test_evidence_partial_permanent_failure_never_marks_ready(database, raw_event):
    _, factory = database
    client = TestClient(create_app(factory, security_settings=ApiSecuritySettings.for_testing()))
    key = client.post("/api/v1/events/cloudwatch", json=raw_event).json()["deduplication_key"]

    cw = _ScriptedCloudWatch(
        describe_seq=[_alarm_response(raw_event)],
        metrics_seq=[_metrics_response()],
        history_seq=[_FakeClientError("AccessDenied", "denied", 403)],
    )
    service = _make_service(factory, cw)

    outcome = service.collect_for_event(
        dedupe_key=key, event_id=raw_event["id"], correlation_id="c1", can_retry=True
    )
    assert outcome.run_status == "partial"
    assert outcome.incident_status == "evidence_partial"
    assert outcome.should_retry is False
    with factory() as session:
        assert session.scalar(select(Incident)).status == "evidence_partial"
        assert session.scalar(select(EventRecord)).processing_status == "evidence_partial"
        statuses = {i.evidence_type: i.status for i in session.scalars(select(EvidenceItem)).all()}
        assert statuses == {
            "alarm_metadata": "collected",
            "metric_observations": "collected",
            "alarm_history": "failed",
        }


def test_evidence_all_failed_marks_evidence_failed(database, raw_event):
    _, factory = database
    client = TestClient(create_app(factory, security_settings=ApiSecuritySettings.for_testing()))
    key = client.post("/api/v1/events/cloudwatch", json=raw_event).json()["deduplication_key"]

    cw = _ScriptedCloudWatch(
        describe_seq=[_FakeClientError("AccessDenied", "denied", 403)],
        metrics_seq=[_FakeClientError("AccessDenied", "denied", 403)],
        history_seq=[_FakeClientError("AccessDenied", "denied", 403)],
    )
    service = _make_service(factory, cw)

    outcome = service.collect_for_event(
        dedupe_key=key, event_id=raw_event["id"], correlation_id="c1", can_retry=True
    )
    assert outcome.run_status == "failed"
    assert outcome.incident_status == "evidence_failed"
    assert outcome.should_retry is False


def test_evidence_unsupported_source_marks_evidence_unsupported(database, raw_event):
    _, factory = database
    client = TestClient(create_app(factory, security_settings=ApiSecuritySettings.for_testing()))
    key = client.post("/api/v1/events/cloudwatch", json=raw_event).json()["deduplication_key"]

    cfg = EvidenceSettings.from_env({"SENTINELOPS_EVIDENCE_BACKEND": "aws"})
    service = EvidenceCollectionService(factory, CollectorRegistry(), cfg)

    outcome = service.collect_for_event(
        dedupe_key=key, event_id=raw_event["id"], correlation_id="c1", can_retry=True
    )
    assert outcome.run_status == "unsupported"
    assert outcome.incident_status == "evidence_unsupported"
    with factory() as session:
        assert session.scalar(select(Incident)).status == "evidence_unsupported"
        assert session.scalar(select(EventRecord)).processing_status == "unsupported"


def test_evidence_upsert_never_overwrites_collected_with_failure(database, raw_event):
    _, factory = database
    client = TestClient(create_app(factory, security_settings=ApiSecuritySettings.for_testing()))
    incident_id = client.post("/api/v1/events/cloudwatch", json=raw_event).json()["incident_id"]
    repo = EvidenceRepository()

    with factory.begin() as session:
        ev = session.scalar(select(EventRecord))
        claim = repo.claim_run(
            session,
            incident_id=ev.incident_id,
            event_record_id=ev.id,
            idempotency_key="r" * 64,
            requested_collectors=1,
        )
        now = datetime.now(timezone.utc)
        good = NormalizedEvidenceItem(
            incident_id=ev.incident_id,
            run_id=claim.run_id,
            dedupe_key="d" * 64,
            evidence_type="alarm_metadata",
            provider="aws",
            collector_id="aws.cloudwatch.alarm_metadata",
            collector_version="1.0",
            resource_ref=raw_event["resources"][0],
            collected_at=now,
            status="collected",
            payload={"ok": True},
            payload_hash=canonical_payload_hash({"ok": True}),
            provenance={"schema_version": 1},
        )
        bad = good.model_copy(
            update={
                "id": uuid4(),
                "status": "failed",
                "payload": {"error_code": "THROTTLING"},
                "payload_hash": canonical_payload_hash({"error_code": "THROTTLING"}),
                "error_code": "THROTTLING",
            }
        )
        repo.upsert_item(session, good)
        repo.upsert_item(session, bad)

    with factory() as session:
        row = session.scalar(select(EvidenceItem).where(EvidenceItem.dedupe_key == "d" * 64))
        assert row.status == "collected"
        assert row.payload_json == {"ok": True}
        assert str(row.incident_id) == incident_id


def test_evidence_collector_timeout_and_untrusted_text_sanitization(database, raw_event):
    _, factory = database
    client = TestClient(create_app(factory, security_settings=ApiSecuritySettings.for_testing()))
    key = client.post("/api/v1/events/cloudwatch", json=raw_event).json()["deduplication_key"]

    class _SlowCloudWatch:
        def describe_alarms(self, **_kwargs):
            return _alarm_response(
                raw_event,
                description="SELECT * FROM incidents;\x00 password=topsecret $(whoami)",
                reason="AKIAIOSFODNN7EXAMPLE triggered",
            )

        def get_metric_data(self, **_kwargs):
            return _metrics_response()

        def describe_alarm_history(self, **_kwargs):
            time.sleep(2.0)
            return _history_response()

    service = _make_service(
        factory,
        _SlowCloudWatch(),
        SENTINELOPS_EVIDENCE_TIMEOUT_SECONDS="0.5",
        SENTINELOPS_EVIDENCE_TOTAL_TIMEOUT_SECONDS="1.0",
    )
    outcome = service.collect_for_event(
        dedupe_key=key, event_id=raw_event["id"], correlation_id="c1", can_retry=False
    )
    assert outcome.run_status == "partial"
    assert outcome.incident_status == "evidence_partial"

    with factory() as session:
        items = {i.evidence_type: i for i in session.scalars(select(EvidenceItem)).all()}
        assert items["alarm_history"].status == "timeout"
        assert items["alarm_history"].error_code == "TIMEOUT"
        meta_payload = items["alarm_metadata"].payload_json
        assert "topsecret" not in meta_payload["alarm_description"]
        assert "\x00" not in meta_payload["alarm_description"]
        assert "AKIAIOSFODNN7EXAMPLE" not in meta_payload["state_reason"]
        assert "[REDACTED]" in meta_payload["alarm_description"]


def test_api_incident_and_evidence_not_found_and_validation(database):
    _, factory = database
    client = TestClient(create_app(factory, security_settings=ApiSecuritySettings.for_testing()))
    missing = str(uuid4())
    assert client.get(f"/api/v1/incidents/{missing}").status_code == 404
    assert client.get(f"/api/v1/incidents/{missing}/evidence").status_code == 404
    assert client.get("/api/v1/incidents/not-a-uuid").status_code == 422
    assert client.get(f"/api/v1/incidents/{missing}/evidence?limit=999").status_code == 422


def test_health_separates_liveness_from_readiness_on_db_failure():
    class _BrokenSession:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, _stmt):
            raise OperationalError("SELECT 1", {}, Exception("sensitive-db-secret"))

    client = TestClient(create_app(lambda: _BrokenSession(), security_settings=ApiSecuritySettings.for_testing()))
    live = client.get("/health/live")
    assert live.status_code == 200
    assert live.json() == {"status": "alive"}

    for path in ("/health", "/health/ready"):
        resp = client.get(path)
        assert resp.status_code == 503
        assert resp.json() == {"status": "unavailable", "database": "unavailable"}
        assert "sensitive-db-secret" not in resp.text
