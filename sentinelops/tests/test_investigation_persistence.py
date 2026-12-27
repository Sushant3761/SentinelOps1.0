import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import sessionmaker

from sentinelops.config.settings import ApiSecuritySettings
from sentinelops.database.models import (
    AuditEvent,
    Base,
    EventRecord,
    EvidenceCollectionRun,
    EvidenceItem,
    Incident,
    InvestigationFinding,
    InvestigationReportRecord,
    InvestigationRun,
)
from sentinelops.evidence.collectors.cloudwatch_alarm import build_default_cloudwatch_collectors
from sentinelops.evidence.registry import CollectorRegistry
from sentinelops.evidence.service import EvidenceCollectionService
from sentinelops.evidence.settings import EvidenceSettings
from sentinelops.ingestion.api import create_app
from sentinelops.investigation.contracts import (
    PermanentProviderError,
    ProviderTimeoutError,
    RetryableProviderError,
    canonical_report_hash,
)
from sentinelops.investigation.gateway import DeterministicFakeGateway
from sentinelops.investigation.service import InvestigationService
from sentinelops.investigation.settings import InvestigationSettings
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


def _settings(**overrides) -> InvestigationSettings:
    env = {
        "SENTINELOPS_INVESTIGATION_BACKEND": "fake",
        "SENTINELOPS_INVESTIGATION_MODEL_ID": "fake-deterministic-v1",
        "SENTINELOPS_INVESTIGATION_TIMEOUT_SECONDS": "5",
        "SENTINELOPS_INVESTIGATION_LEASE_SECONDS": "30",
        "SENTINELOPS_INVESTIGATION_MAX_ATTEMPTS": "3",
        "SENTINELOPS_INVESTIGATION_MAX_VALIDATION_RETRIES": "1",
        "SENTINELOPS_INVESTIGATION_OWNER": "test-worker",
    }
    env.update(overrides)
    return InvestigationSettings.from_env(env)


def _seed_incident_with_evidence(
    sessions: sessionmaker,
    *,
    incident_status: str = "evidence_ready",
    evidence_run_status: str | None = "complete",
    item_statuses: list[tuple[str, str]] | None = None,
) -> tuple[UUID, UUID | None, list[UUID]]:
    now = datetime(2026, 11, 3, 14, 32, 18, tzinfo=timezone.utc)
    incident_id = uuid4()
    event_id = uuid4()
    run_id = uuid4() if evidence_run_status is not None else None
    item_ids: list[UUID] = []

    with sessions.begin() as session:
        session.add(
            Incident(
                id=incident_id,
                source="aws.cloudwatch",
                source_event_id=f"evt-{incident_id}",
                dedupe_key=uuid4().hex + uuid4().hex,
                account_id="123456789012",
                region="us-east-1",
                alarm_name="payments-5xx",
                resource_ref="arn:aws:cloudwatch:us-east-1:123456789012:alarm:payments-5xx",
                severity="critical",
                status=incident_status,
                opened_at=now,
            )
        )
        session.add(
            EventRecord(
                id=event_id,
                incident_id=incident_id,
                provider_event_id=f"evt-{incident_id}",
                event_source="aws.cloudwatch",
                dedupe_key=uuid4().hex + uuid4().hex,
                event_timestamp=now,
                processing_status="processed",
            )
        )
        session.flush()
        if run_id is not None and evidence_run_status is not None:
            session.add(
                EvidenceCollectionRun(
                    id=run_id,
                    incident_id=incident_id,
                    event_record_id=event_id,
                    idempotency_key=uuid4().hex + uuid4().hex,
                    status=evidence_run_status,
                    requested_collectors=len(item_statuses or []),
                    succeeded_collectors=sum(
                        1 for _, st in (item_statuses or []) if st in {"collected", "empty"}
                    ),
                    failed_collectors=sum(
                        1 for _, st in (item_statuses or []) if st not in {"collected", "empty"}
                    ),
                    attempts=1,
                    started_at=now,
                    completed_at=now,
                )
            )
            session.flush()
            for idx, (ev_type, status) in enumerate(item_statuses or []):
                eid = uuid4()
                item_ids.append(eid)
                session.add(
                    EvidenceItem(
                        id=eid,
                        incident_id=incident_id,
                        run_id=run_id,
                        dedupe_key=uuid4().hex + uuid4().hex,
                        evidence_type=ev_type,
                        provider="aws",
                        collector_id=f"aws.cloudwatch.{ev_type}",
                        collector_version="1.0",
                        resource_ref="arn:aws:cloudwatch:us-east-1:123456789012:alarm:payments-5xx",
                        status=status,
                        collected_at=now + timedelta(seconds=idx),
                        payload_json={"alarm_name": "payments-5xx", "status": status},
                        payload_hash=uuid4().hex + uuid4().hex,
                        truncated=False,
                        error_code="ACCESS_DENIED" if status == "failed" else None,
                        error_message="denied" if status == "failed" else None,
                        provenance_json={"schema_version": 1},
                    )
                )
    return incident_id, run_id, item_ids


def _valid_report_json(fact_ids: list[UUID], *, confidence: str = "high", summary: str = "Valid report") -> str:
    return json.dumps(
        {
            "schema_version": "1.0",
            "summary": summary,
            "overall_confidence": confidence,
            "observed_facts": [
                {
                    "statement": "Alarm metadata collected",
                    "evidence_ids": [str(eid) for eid in fact_ids],
                }
            ]
            if fact_ids
            else [],
            "hypotheses": [
                {
                    "statement": "Possible upstream error spike",
                    "confidence": "low",
                    "supporting_evidence_ids": [str(eid) for eid in fact_ids],
                    "rationale": "Consistent with alarm threshold breach",
                }
            ]
            if fact_ids
            else [],
            "contributing_factors": [],
            "impact_assessment": {
                "scope": "payments-5xx",
                "severity_assessment": "critical" if fact_ids else "unknown",
                "confidence": confidence,
                "evidence_ids": [str(eid) for eid in fact_ids],
            },
            "diagnostic_next_steps": [
                {
                    "step": "Check recent deployments (read-only)",
                    "read_only": True,
                    "rationale": "Identify correlated change",
                }
            ],
            "limitations": [],
            "missing_evidence": [],
        }
    )


def test_complete_investigation_persists_report_findings_hash_and_keeps_incident_status(database):
    _, sessions = database
    incident_id, _, item_ids = _seed_incident_with_evidence(
        sessions,
        incident_status="evidence_ready",
        evidence_run_status="complete",
        item_statuses=[("alarm_metadata", "collected"), ("metric_observations", "collected")],
    )
    gateway = DeterministicFakeGateway()
    service = InvestigationService(sessions, gateway, _settings())

    outcome = service.investigate_incident(incident_id)
    assert outcome.run_status == "completed"
    assert outcome.should_retry is False
    assert outcome.run_id is not None

    with sessions() as session:
        incident = session.get(Incident, incident_id)
        assert incident is not None and incident.status == "evidence_ready"
        run = session.get(InvestigationRun, outcome.run_id)
        assert run is not None and run.status == "completed" and run.lease_owner is None
        report = session.scalar(
            select(InvestigationReportRecord).where(InvestigationReportRecord.run_id == run.id)
        )
        assert report is not None
        assert report.grounding_status == "verified"
        assert report.report_hash == canonical_report_hash(report.report_json)
        assert sorted(report.cited_evidence_ids) == sorted(str(eid) for eid in item_ids)
        findings = list(
            session.scalars(
                select(InvestigationFinding).where(InvestigationFinding.report_id == report.id)
            ).all()
        )
        kinds = {f.kind for f in findings}
        assert {"observed_fact", "hypothesis", "diagnostic_step"} <= kinds
        actions = list(
            session.scalars(
                select(AuditEvent.action).where(AuditEvent.correlation_id == str(run.id))
            ).all()
        )
        assert "investigation.started" in actions
        assert "investigation.completed" in actions

    # Duplicate call with same idempotency_key returns existing run without calling gateway twice.
    duplicate = service.investigate_incident(incident_id)
    assert duplicate.already_terminal is True
    assert duplicate.run_id == outcome.run_id
    assert len(gateway.calls) == 1


def test_partial_and_missing_evidence_complete_limited_without_mutating_incident_status(database):
    _, sessions = database
    partial_id, _, _ = _seed_incident_with_evidence(
        sessions,
        incident_status="evidence_partial",
        evidence_run_status="partial",
        item_statuses=[("alarm_metadata", "collected"), ("alarm_history", "failed")],
    )
    missing_id, _, _ = _seed_incident_with_evidence(
        sessions,
        incident_status="received",
        evidence_run_status=None,
        item_statuses=[],
    )
    service = InvestigationService(sessions, DeterministicFakeGateway(), _settings())

    partial_outcome = service.investigate_incident(partial_id)
    assert partial_outcome.run_status == "completed_limited"
    missing_outcome = service.investigate_incident(missing_id)
    assert missing_outcome.run_status == "completed_limited"

    with sessions() as session:
        assert session.get(Incident, partial_id).status == "evidence_partial"
        assert session.get(Incident, missing_id).status == "received"
        p_report = session.scalar(
            select(InvestigationReportRecord).where(InvestigationReportRecord.run_id == partial_outcome.run_id)
        )
        m_report = session.scalar(
            select(InvestigationReportRecord).where(InvestigationReportRecord.run_id == missing_outcome.run_id)
        )
        assert p_report is not None and p_report.grounding_status == "verified_limited"
        assert p_report.overall_confidence in {"medium", "low"}
        assert p_report.report_json["limitations"]
        assert p_report.report_json["missing_evidence"]
        assert m_report is not None and m_report.grounding_status == "verified_limited"
        assert m_report.overall_confidence == "insufficient_evidence"
        assert m_report.report_json["observed_facts"] == []
        assert m_report.report_json["impact_assessment"]["severity_assessment"] == "unknown"


def test_bounded_validation_retry_succeeds_once_and_terminates_after_second_failure(database):
    _, sessions = database
    ok_incident, _, ok_items = _seed_incident_with_evidence(
        sessions,
        item_statuses=[("alarm_metadata", "collected")],
    )
    gw_ok = DeterministicFakeGateway(responses=["{not-json", _valid_report_json(ok_items)])
    outcome_ok = InvestigationService(sessions, gw_ok, _settings()).investigate_incident(ok_incident)
    assert outcome_ok.run_status == "completed"
    assert outcome_ok.validation_attempts == 1
    assert len(gw_ok.calls) == 2

    fail_incident, _, _ = _seed_incident_with_evidence(
        sessions,
        item_statuses=[("alarm_metadata", "collected")],
    )
    gw_fail = DeterministicFakeGateway(responses=["{bad1", "{bad2", "{never-called"])
    outcome_fail = InvestigationService(sessions, gw_fail, _settings()).investigate_incident(fail_incident)
    assert outcome_fail.run_status == "failed_validation"
    assert outcome_fail.should_retry is False
    assert outcome_fail.validation_attempts == 2
    assert len(gw_fail.calls) == 2

    with sessions() as session:
        assert (
            session.scalar(
                select(InvestigationReportRecord).where(InvestigationReportRecord.run_id == outcome_fail.run_id)
            )
            is None
        )


def test_invalid_evidence_reference_and_failed_evidence_fact_fail_immediately_without_retry(database):
    _, sessions = database
    inc_id, _, _ = _seed_incident_with_evidence(
        sessions,
        item_statuses=[("alarm_metadata", "collected"), ("alarm_history", "failed")],
    )
    # Cross-incident / unknown evidence ID must fail immediately (1 call only).
    gw_ghost = DeterministicFakeGateway(responses=[_valid_report_json([uuid4()])])
    out_ghost = InvestigationService(sessions, gw_ghost, _settings()).investigate_incident(inc_id)
    assert out_ghost.run_status == "failed_validation"
    assert out_ghost.error_code == "INVALID_EVIDENCE_REFERENCE"
    assert len(gw_ghost.calls) == 1

    # Citing failed item as observed_fact on a fresh incident must fail immediately (1 call only).
    inc_id_2, _, items_2 = _seed_incident_with_evidence(
        sessions,
        item_statuses=[("alarm_history", "failed")],
    )
    gw_failed = DeterministicFakeGateway(responses=[_valid_report_json(items_2)])
    out_failed = InvestigationService(sessions, gw_failed, _settings()).investigate_incident(inc_id_2)
    assert out_failed.run_status == "failed_validation"
    assert out_failed.error_code == "UNSUPPORTED_FACT_CLAIM"
    assert len(gw_failed.calls) == 1


def test_retryable_and_permanent_provider_errors_and_attempt_exhaustion(database):
    _, sessions = database
    inc_id, _, items = _seed_incident_with_evidence(
        sessions,
        item_statuses=[("alarm_metadata", "collected")],
    )
    gw = DeterministicFakeGateway(
        responses=[ProviderTimeoutError("timed out"), _valid_report_json(items)]
    )
    service = InvestigationService(sessions, gw, _settings())

    first = service.investigate_incident(inc_id)
    assert first.run_status == "failed_retryable"
    assert first.should_retry is True

    second = service.investigate_incident(inc_id)
    assert second.run_status == "completed"
    assert second.run_id == first.run_id

    perm_inc, _, _ = _seed_incident_with_evidence(
        sessions,
        item_statuses=[("alarm_metadata", "collected")],
    )
    perm_out = InvestigationService(
        sessions,
        DeterministicFakeGateway(responses=[PermanentProviderError("UNAUTHORIZED", "bad key password=secret")]),
        _settings(),
    ).investigate_incident(perm_inc)
    assert perm_out.run_status == "failed"
    assert perm_out.should_retry is False
    with sessions() as session:
        run = session.get(InvestigationRun, perm_out.run_id)
        assert run is not None and run.error_summary is not None and "secret" not in run.error_summary

    exhaust_inc, _, _ = _seed_incident_with_evidence(
        sessions,
        item_statuses=[("alarm_metadata", "collected")],
    )
    exhaust_svc = InvestigationService(
        sessions,
        DeterministicFakeGateway(responses=[RetryableProviderError("RATE_LIMIT", "429")]),
        _settings(SENTINELOPS_INVESTIGATION_MAX_ATTEMPTS="2"),
    )
    assert exhaust_svc.investigate_incident(exhaust_inc).run_status == "failed_retryable"
    final_attempt = exhaust_svc.investigate_incident(exhaust_inc)
    assert final_attempt.run_status == "failed"
    assert final_attempt.should_retry is False


def test_stale_worker_cannot_overwrite_reclaimed_run_and_active_lease_blocks_duplicate(database):
    _, sessions = database
    inc_id, _, items = _seed_incident_with_evidence(
        sessions,
        item_statuses=[("alarm_metadata", "collected")],
    )
    repo = InvestigationService(sessions, DeterministicFakeGateway(), _settings()).repository

    with sessions.begin() as session:
        claim_a = repo.claim_run(
            session,
            incident_id=inc_id,
            evidence_run_id=None,
            idempotency_key="k" * 64,
            evidence_completeness="complete",
            provider_id="fake",
            model_id="m",
            prompt_version="1.0",
            schema_version="1.0",
            owner="worker-a",
            lease_seconds=60,
        )
    assert claim_a.lease_owner is not None

    # Active lease prevents duplicate concurrent claim.
    with sessions.begin() as session:
        blocked = repo.claim_run(
            session,
            incident_id=inc_id,
            evidence_run_id=None,
            idempotency_key="k" * 64,
            evidence_completeness="complete",
            provider_id="fake",
            model_id="m",
            prompt_version="1.0",
            schema_version="1.0",
            owner="worker-b",
            lease_seconds=60,
        )
    assert blocked.active_elsewhere is True

    # Expire worker-a's lease and let worker-b reclaim.
    with sessions.begin() as session:
        run = session.get(InvestigationRun, claim_a.run_id)
        assert run is not None
        run.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)

    with sessions.begin() as session:
        claim_b = repo.claim_run(
            session,
            incident_id=inc_id,
            evidence_run_id=None,
            idempotency_key="k" * 64,
            evidence_completeness="complete",
            provider_id="fake",
            model_id="m",
            prompt_version="1.0",
            schema_version="1.0",
            owner="worker-b",
            lease_seconds=60,
        )
    assert claim_b.lease_owner is not None and claim_b.lease_owner != claim_a.lease_owner

    # Stale worker-a fails to overwrite.
    with sessions.begin() as session:
        overwritten = repo.record_failure(
            session,
            run_id=claim_a.run_id,
            incident_id=inc_id,
            lease_owner=claim_a.lease_owner,
            status="failed",
            error_code="STALE",
            error_summary="stale write",
        )
    assert overwritten is False


def test_db_constraints_enforce_cross_incident_and_finding_integrity(database):
    _, sessions = database
    inc_a, _, _ = _seed_incident_with_evidence(sessions, item_statuses=[])
    inc_b, _, _ = _seed_incident_with_evidence(sessions, item_statuses=[])
    run_a = uuid4()
    report_a = uuid4()

    with sessions.begin() as session:
        session.add(
            InvestigationRun(
                id=run_a,
                incident_id=inc_a,
                idempotency_key="1" * 64,
                evidence_completeness="missing",
                status="completed_limited",
                provider_id="fake",
                model_id="m",
                prompt_version="1.0",
                schema_version="1.0",
            )
        )

    # Report referencing run_a with mismatched incident_id inc_b must fail composite FK.
    with pytest.raises(IntegrityError):
        with sessions.begin() as session:
            session.add(
                InvestigationReportRecord(
                    id=report_a,
                    run_id=run_a,
                    incident_id=inc_b,
                    summary="bad",
                    overall_confidence="insufficient_evidence",
                    report_json={},
                    report_hash="h" * 64,
                    cited_evidence_ids=[],
                    grounding_status="verified_limited",
                    schema_version="1.0",
                )
            )

    with sessions.begin() as session:
        session.add(
            InvestigationReportRecord(
                id=report_a,
                run_id=run_a,
                incident_id=inc_a,
                summary="ok",
                overall_confidence="insufficient_evidence",
                report_json={},
                report_hash="h" * 64,
                cited_evidence_ids=[],
                grounding_status="verified_limited",
                schema_version="1.0",
            )
        )

    # observed_fact with empty evidence_ids must violate CHECK constraint.
    with pytest.raises(IntegrityError):
        with sessions.begin() as session:
            session.add(
                InvestigationFinding(
                    report_id=report_a,
                    incident_id=inc_a,
                    kind="observed_fact",
                    ordinal=0,
                    statement="ungrounded",
                    confidence=None,
                    evidence_ids=[],
                )
            )

    # Finding referencing report_a with mismatched incident_id inc_b must fail composite FK.
    with pytest.raises(IntegrityError):
        with sessions.begin() as session:
            session.add(
                InvestigationFinding(
                    report_id=report_a,
                    incident_id=inc_b,
                    kind="diagnostic_step",
                    ordinal=0,
                    statement="mismatch",
                    confidence=None,
                    evidence_ids=[],
                )
            )


def test_tx2_db_failure_propagates_cleanly(database):
    _, sessions = database
    inc_id, _, _ = _seed_incident_with_evidence(sessions, item_statuses=[("alarm_metadata", "collected")])
    service = InvestigationService(sessions, DeterministicFakeGateway(), _settings())

    def _boom(*_args, **_kwargs):
        raise OperationalError("INSERT ...", {}, Exception("connection reset"))

    service.repository.complete_with_report = _boom  # type: ignore[method-assign]
    with pytest.raises(OperationalError):
        service.investigate_incident(inc_id)


def test_disabled_backend_is_noop_and_no_post_endpoint_exists(database):
    _, sessions = database
    inc_id, _, _ = _seed_incident_with_evidence(sessions, item_statuses=[])
    disabled_cfg = InvestigationSettings.from_env({"SENTINELOPS_INVESTIGATION_BACKEND": "disabled"})
    outcome = InvestigationService(sessions, None, disabled_cfg).investigate_incident(inc_id)
    assert outcome.run_status == "skipped_disabled"
    assert outcome.run_id is None

    client = TestClient(create_app(sessions, security_settings=ApiSecuritySettings.for_testing()))
    assert client.post(f"/api/v1/incidents/{inc_id}/investigations").status_code == 405


class _StubCollector:
    def __init__(self, collector_id: str, evidence_type: str):
        self.collector_id = collector_id
        self.version = "1.0"
        self.evidence_type = evidence_type
        self.provider = "aws"

    def supports(self, _ctx):
        return True

    def collect(self, ctx, _limits):
        from sentinelops.evidence.contracts import CollectedEvidenceDraft

        return [
            CollectedEvidenceDraft(
                evidence_type=self.evidence_type,
                provider="aws",
                collector_id=self.collector_id,
                collector_version="1.0",
                resource_ref=ctx.resource_ref,
                status="collected",
                payload={"alarm_name": ctx.alarm_name},
                provenance={"schema_version": 1},
            )
        ]


def test_end_to_end_ingest_dispatch_worker_evidence_investigation_and_get_api(database, raw_event):
    _, sessions = database
    client = TestClient(create_app(sessions, security_settings=ApiSecuritySettings.for_testing()))
    ingested = client.post("/api/v1/events/cloudwatch", json=raw_event)
    assert ingested.status_code == 200
    incident_id = ingested.json()["incident_id"]

    queue = PostgresQueue(sessions, lease_seconds=30, max_attempts=3)
    assert OutboxDispatcher(sessions, queue).dispatch_one() is True

    registry = CollectorRegistry(enabled_collector_ids=("aws.cloudwatch.alarm_metadata",))
    registry.register(_StubCollector("aws.cloudwatch.alarm_metadata", "alarm_metadata"))
    ev_cfg = EvidenceSettings.from_env(
        {
            "SENTINELOPS_EVIDENCE_BACKEND": "aws",
            "SENTINELOPS_ENABLED_COLLECTORS": "aws.cloudwatch.alarm_metadata",
        }
    )
    ev_svc = EvidenceCollectionService(sessions, registry, ev_cfg)
    inv_svc = InvestigationService(sessions, DeterministicFakeGateway(), _settings())

    worker = EventWorker(sessions, queue, max_attempts=3, evidence_service=ev_svc, investigation_service=inv_svc)
    assert worker.process_one(wait_seconds=0) is True

    # GET /api/v1/incidents/{id} keeps Phase 3 incident status intact.
    inc_resp = client.get(f"/api/v1/incidents/{incident_id}")
    assert inc_resp.status_code == 200
    assert inc_resp.json()["status"] == "evidence_ready"

    # GET /api/v1/incidents/{id}/investigations
    list_resp = client.get(f"/api/v1/incidents/{incident_id}/investigations")
    assert list_resp.status_code == 200
    assert list_resp.json()["count"] == 1
    run_id = list_resp.json()["items"][0]["id"]

    # GET /api/v1/incidents/{id}/investigation
    latest_resp = client.get(f"/api/v1/incidents/{incident_id}/investigation")
    assert latest_resp.status_code == 200
    body = latest_resp.json()
    assert body["run"]["status"] == "completed"
    assert body["report"]["grounding_status"] == "verified"
    assert len(body["findings"]) >= 2

    # GET /api/v1/investigations/{run_id}
    run_resp = client.get(f"/api/v1/investigations/{run_id}")
    assert run_resp.status_code == 200
    assert run_resp.json()["report"]["report_hash"] == body["report"]["report_hash"]

    # 404 / 422 checks
    assert client.get(f"/api/v1/incidents/{uuid4()}/investigation").status_code == 404
    assert client.get(f"/api/v1/investigations/{uuid4()}").status_code == 404
    assert client.get("/api/v1/investigations/not-a-uuid").status_code == 422
