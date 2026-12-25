"""Orchestrates evidence-grounded incident investigation without holding DB locks across model calls."""

import logging
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from sentinelops.database.models import EventRecord, EvidenceCollectionRun, EvidenceItem, Incident
from sentinelops.investigation.contracts import (
    EvidenceSnapshot,
    GroundingValidationError,
    InvestigationContext,
    InvestigationRunStatus,
    OutputSchemaError,
    PROMPT_VERSION,
    PermanentProviderError,
    PromptTooLargeError,
    REPORT_SCHEMA_VERSION,
    ResponseTooLargeError,
    RetryableProviderError,
    derive_evidence_completeness,
    investigation_idempotency_key,
)
from sentinelops.investigation.gateway import ModelGateway, invoke_gateway_safely
from sentinelops.investigation.grounding import ValidatedInvestigation, parse_and_validate_report
from sentinelops.investigation.prompt_builder import build_model_request
from sentinelops.investigation.repository import InvestigationRepository
from sentinelops.investigation.settings import InvestigationSettings

logger = logging.getLogger("sentinelops.investigation")


@dataclass(frozen=True)
class InvestigationOutcome:
    run_id: UUID | None
    run_status: str
    should_retry: bool
    already_terminal: bool = False
    active_elsewhere: bool = False
    lease_lost: bool = False
    validation_attempts: int = 0
    error_code: str | None = None
    error_summary: str | None = None


class InvestigationService:
    """Two-short-TX investigation coordinator (never mutates incidents.status)."""

    def __init__(
        self,
        sessions: sessionmaker[Session],
        gateway: ModelGateway | None,
        settings: InvestigationSettings,
        repository: InvestigationRepository | None = None,
    ) -> None:
        self.sessions = sessions
        self.gateway = gateway
        self.settings = settings
        self.repository = repository or InvestigationRepository()

    def investigate_for_event(self, *, dedupe_key: str) -> InvestigationOutcome:
        """Resolve an EventRecord by dedupe key and run investigation for its incident."""
        if self.settings.backend == "disabled" or self.gateway is None:
            return InvestigationOutcome(
                run_id=None,
                run_status="skipped_disabled",
                should_retry=False,
            )
        with self.sessions() as session:
            incident_id = session.scalar(
                select(EventRecord.incident_id).where(EventRecord.dedupe_key == dedupe_key)
            )
        if incident_id is None:
            return InvestigationOutcome(
                run_id=None,
                run_status="failed",
                should_retry=False,
                error_code="EVENT_NOT_FOUND",
                error_summary="event record does not exist",
            )
        return self.investigate_incident(incident_id)

    def investigate_incident(self, incident_id: UUID) -> InvestigationOutcome:
        """Execute an idempotent, lease-guarded investigation using two short DB transactions."""
        if self.settings.backend == "disabled" or self.gateway is None:
            return InvestigationOutcome(
                run_id=None,
                run_status="skipped_disabled",
                should_retry=False,
            )

        # DB TX 1: Load incident + latest evidence snapshot, claim run with PostgreSQL func.now() lease.
        with self.sessions.begin() as session:
            incident = session.get(Incident, incident_id)
            if incident is None:
                return InvestigationOutcome(
                    run_id=None,
                    run_status="failed",
                    should_retry=False,
                    error_code="INCIDENT_NOT_FOUND",
                    error_summary="incident does not exist",
                )

            evidence_run = session.scalar(
                select(EvidenceCollectionRun)
                .where(EvidenceCollectionRun.incident_id == incident.id)
                .order_by(EvidenceCollectionRun.created_at.desc(), EvidenceCollectionRun.id.desc())
                .limit(1)
            )
            evidence_rows: list[EvidenceItem] = []
            if evidence_run is not None:
                evidence_rows = list(
                    session.scalars(
                        select(EvidenceItem)
                        .where(
                            EvidenceItem.incident_id == incident.id,
                            EvidenceItem.run_id == evidence_run.id,
                        )
                        .order_by(EvidenceItem.collected_at.asc(), EvidenceItem.id.asc())
                    ).all()
                )

            snapshots = tuple(
                EvidenceSnapshot(
                    id=row.id,
                    evidence_type=row.evidence_type,
                    provider=row.provider,
                    collector_id=row.collector_id,
                    resource_ref=row.resource_ref,
                    status=row.status,
                    collected_at=row.collected_at,
                    observation_start=row.observation_start,
                    observation_end=row.observation_end,
                    payload=row.payload_json,
                    payload_hash=row.payload_hash,
                    truncated=row.truncated,
                    error_code=row.error_code,
                    error_message=row.error_message,
                    provenance=row.provenance_json,
                )
                for row in evidence_rows
            )

            completeness = derive_evidence_completeness(
                evidence_run_status=evidence_run.status if evidence_run is not None else None,
                evidence_items=snapshots,
            )
            idempotency_key = investigation_idempotency_key(
                incident_id=incident.id,
                evidence_run_id=evidence_run.id if evidence_run is not None else None,
                evidence_hashes=[item.payload_hash for item in snapshots],
                prompt_version=PROMPT_VERSION,
                schema_version=REPORT_SCHEMA_VERSION,
                provider_id=self.gateway.provider_id,
                model_id=self.gateway.model_id,
            )
            context = InvestigationContext(
                incident_id=incident.id,
                evidence_run_id=evidence_run.id if evidence_run is not None else None,
                evidence_completeness=completeness,
                source=incident.source,
                account_id=incident.account_id,
                region=incident.region,
                alarm_name=incident.alarm_name,
                resource_ref=incident.resource_ref,
                severity=incident.severity,
                opened_at=incident.opened_at,
                evidence_items=snapshots,
            )

            claim = self.repository.claim_run(
                session,
                incident_id=incident.id,
                evidence_run_id=evidence_run.id if evidence_run is not None else None,
                idempotency_key=idempotency_key,
                evidence_completeness=completeness,
                provider_id=self.gateway.provider_id,
                model_id=self.gateway.model_id,
                prompt_version=PROMPT_VERSION,
                schema_version=REPORT_SCHEMA_VERSION,
                owner=self.settings.owner,
                lease_seconds=self.settings.lease_seconds,
            )

        if claim.already_terminal:
            return InvestigationOutcome(
                run_id=claim.run_id,
                run_status=claim.status,
                should_retry=False,
                already_terminal=True,
                validation_attempts=claim.validation_attempts,
            )
        if claim.active_elsewhere or claim.lease_owner is None:
            return InvestigationOutcome(
                run_id=claim.run_id,
                run_status=claim.status,
                should_retry=False,
                active_elsewhere=True,
                validation_attempts=claim.validation_attempts,
            )

        # No DB transaction or row lock is held from here through gateway call and validation.
        prompt_bytes = 0
        response_bytes = 0
        total_latency_ms = 0
        validation_attempts = claim.validation_attempts
        validated: ValidatedInvestigation | None = None
        failure_status: InvestigationRunStatus | None = None
        error_code: str | None = None
        error_summary: str | None = None
        should_retry = False

        try:
            model_request = build_model_request(
                context,
                max_prompt_bytes=self.settings.max_prompt_bytes,
                max_response_bytes=self.settings.max_response_bytes,
                timeout_seconds=self.settings.timeout_seconds,
            )
            prompt_bytes = len(model_request.system_instructions.encode("utf-8")) + len(
                model_request.untrusted_evidence_json.encode("utf-8")
            )
        except PromptTooLargeError as exc:
            failure_status = "failed"
            error_code = exc.code
            error_summary = str(exc)
        else:
            while True:
                try:
                    response = invoke_gateway_safely(self.gateway, model_request)
                    response_bytes = len(response.raw_text.encode("utf-8"))
                    total_latency_ms += max(0, response.latency_ms)
                    validated = parse_and_validate_report(
                        response.raw_text,
                        context,
                        max_report_bytes=self.settings.max_report_bytes,
                    )
                    break
                except OutputSchemaError as exc:
                    validation_attempts += 1
                    logger.warning(
                        "investigation output failed JSON/schema validation",
                        extra={
                            "run_id": str(claim.run_id),
                            "incident_id": str(incident_id),
                            "error_code": exc.code,
                            "validation_attempts": validation_attempts,
                        },
                    )
                    if validation_attempts <= self.settings.max_validation_retries:
                        # Single bounded retry strictly for malformed JSON or schema violations.
                        continue
                    failure_status = "failed_validation"
                    error_code = exc.code
                    error_summary = str(exc)
                    break
                except (GroundingValidationError, ResponseTooLargeError) as exc:
                    logger.warning(
                        "investigation output rejected without retry",
                        extra={
                            "run_id": str(claim.run_id),
                            "incident_id": str(incident_id),
                            "error_code": exc.code,
                        },
                    )
                    failure_status = "failed_validation"
                    error_code = exc.code
                    error_summary = str(exc)
                    break
                except RetryableProviderError as exc:
                    logger.warning(
                        "investigation retryable provider error",
                        extra={
                            "run_id": str(claim.run_id),
                            "incident_id": str(incident_id),
                            "error_code": exc.code,
                            "attempts": claim.attempts,
                        },
                    )
                    if claim.attempts < self.settings.max_attempts:
                        failure_status = "failed_retryable"
                        should_retry = True
                    else:
                        failure_status = "failed"
                        should_retry = False
                    error_code = exc.code
                    error_summary = str(exc)
                    break
                except PermanentProviderError as exc:
                    logger.warning(
                        "investigation permanent provider error",
                        extra={
                            "run_id": str(claim.run_id),
                            "incident_id": str(incident_id),
                            "error_code": exc.code,
                        },
                    )
                    failure_status = "failed"
                    error_code = exc.code
                    error_summary = str(exc)
                    break

        # DB TX 2: Lease-guarded atomic persistence of report + findings + run status + audit event.
        if validated is not None:
            run_status: InvestigationRunStatus = (
                "completed" if context.evidence_completeness == "complete" else "completed_limited"
            )
            with self.sessions.begin() as session:
                updated = self.repository.complete_with_report(
                    session,
                    run_id=claim.run_id,
                    incident_id=incident_id,
                    lease_owner=claim.lease_owner,
                    run_status=run_status,
                    validated=validated,
                    prompt_bytes=prompt_bytes,
                    response_bytes=response_bytes,
                    latency_ms=total_latency_ms,
                    validation_attempts=validation_attempts,
                )
            if not updated:
                logger.warning(
                    "investigation lease lost before persisting report",
                    extra={"run_id": str(claim.run_id), "incident_id": str(incident_id)},
                )
                return InvestigationOutcome(
                    run_id=claim.run_id,
                    run_status="lease_lost",
                    should_retry=False,
                    lease_lost=True,
                    validation_attempts=validation_attempts,
                )
            return InvestigationOutcome(
                run_id=claim.run_id,
                run_status=run_status,
                should_retry=False,
                validation_attempts=validation_attempts,
            )

        assert failure_status is not None
        assert error_code is not None
        assert error_summary is not None
        with self.sessions.begin() as session:
            updated = self.repository.record_failure(
                session,
                run_id=claim.run_id,
                incident_id=incident_id,
                lease_owner=claim.lease_owner,
                status=failure_status,
                error_code=error_code,
                error_summary=error_summary,
                prompt_bytes=prompt_bytes,
                response_bytes=response_bytes,
                latency_ms=total_latency_ms if total_latency_ms > 0 else None,
                validation_attempts=validation_attempts,
            )
        if not updated:
            logger.warning(
                "investigation lease lost before persisting failure",
                extra={"run_id": str(claim.run_id), "incident_id": str(incident_id)},
            )
            return InvestigationOutcome(
                run_id=claim.run_id,
                run_status="lease_lost",
                should_retry=False,
                lease_lost=True,
                validation_attempts=validation_attempts,
                error_code=error_code,
                error_summary=error_summary,
            )
        return InvestigationOutcome(
            run_id=claim.run_id,
            run_status=failure_status,
            should_retry=should_retry,
            validation_attempts=validation_attempts,
            error_code=error_code,
            error_summary=error_summary,
        )
