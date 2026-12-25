"""PostgreSQL repository for investigation runs, reports, findings, and audit events."""

import hashlib
import json
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from sentinelops.database.models import (
    AuditEvent,
    InvestigationFinding,
    InvestigationReportRecord,
    InvestigationRun,
)
from sentinelops.evidence.sanitizer import sanitize_text
from sentinelops.investigation.contracts import (
    EvidenceCompleteness,
    InvestigationRunStatus,
    SUCCESSFUL_INVESTIGATION_STATUSES,
    TERMINAL_INVESTIGATION_STATUSES,
)
from sentinelops.investigation.grounding import ValidatedInvestigation


@dataclass(frozen=True)
class ClaimInvestigationResult:
    run_id: UUID
    status: str
    lease_owner: str | None
    already_terminal: bool
    active_elsewhere: bool
    attempts: int
    validation_attempts: int


class InvestigationRepository:
    def claim_run(
        self,
        session: Session,
        *,
        incident_id: UUID,
        evidence_run_id: UUID | None,
        idempotency_key: str,
        evidence_completeness: EvidenceCompleteness,
        provider_id: str,
        model_id: str,
        prompt_version: str,
        schema_version: str,
        owner: str,
        lease_seconds: int,
    ) -> ClaimInvestigationResult:
        """Atomically create or claim an investigation run using PostgreSQL func.now()."""
        now = session.execute(select(func.now())).scalar_one()
        stmt = (
            insert(InvestigationRun)
            .values(
                incident_id=incident_id,
                evidence_run_id=evidence_run_id,
                idempotency_key=idempotency_key,
                evidence_completeness=evidence_completeness,
                status="pending",
                provider_id=provider_id,
                model_id=model_id,
                prompt_version=prompt_version,
                schema_version=schema_version,
            )
            .on_conflict_do_nothing(constraint="uq_investigation_runs_idempotency_key")
        )
        session.execute(stmt)

        run = session.scalar(
            select(InvestigationRun)
            .where(InvestigationRun.idempotency_key == idempotency_key)
            .with_for_update()
        )
        if run is None:
            raise RuntimeError("investigation run disappeared during claim")

        if run.status in TERMINAL_INVESTIGATION_STATUSES:
            return ClaimInvestigationResult(
                run_id=run.id,
                status=run.status,
                lease_owner=None,
                already_terminal=True,
                active_elsewhere=False,
                attempts=run.attempts,
                validation_attempts=run.validation_attempts,
            )

        if run.status == "running" and run.lease_expires_at is not None and run.lease_expires_at > now:
            return ClaimInvestigationResult(
                run_id=run.id,
                status=run.status,
                lease_owner=run.lease_owner,
                already_terminal=False,
                active_elsewhere=True,
                attempts=run.attempts,
                validation_attempts=run.validation_attempts,
            )

        lease_owner = f"{owner}:{uuid4()}"
        run.status = "running"
        run.attempts += 1
        run.lease_owner = lease_owner
        run.lease_expires_at = now + timedelta(seconds=lease_seconds)
        run.started_at = run.started_at or now
        run.updated_at = now

        session.add(
            AuditEvent(
                incident_id=incident_id,
                actor="investigation-service",
                action="investigation.started",
                occurred_at=now,
                correlation_id=str(run.id),
                payload_hash=hashlib.sha256(
                    json.dumps(
                        {
                            "run_id": str(run.id),
                            "attempt": run.attempts,
                            "provider_id": provider_id,
                            "model_id": model_id,
                        },
                        sort_keys=True,
                    ).encode("utf-8")
                ).hexdigest(),
            )
        )

        return ClaimInvestigationResult(
            run_id=run.id,
            status=run.status,
            lease_owner=lease_owner,
            already_terminal=False,
            active_elsewhere=False,
            attempts=run.attempts,
            validation_attempts=run.validation_attempts,
        )

    def complete_with_report(
        self,
        session: Session,
        *,
        run_id: UUID,
        incident_id: UUID,
        lease_owner: str,
        run_status: InvestigationRunStatus,
        validated: ValidatedInvestigation,
        prompt_bytes: int,
        response_bytes: int,
        latency_ms: int,
        validation_attempts: int,
    ) -> bool:
        """Atomically persist report, normalized findings, run state, and audit row (lease-guarded)."""
        if run_status not in SUCCESSFUL_INVESTIGATION_STATUSES:
            raise ValueError(f"complete_with_report requires successful status, got {run_status!r}")
        now = session.execute(select(func.now())).scalar_one()
        run = session.scalar(
            select(InvestigationRun)
            .where(
                InvestigationRun.id == run_id,
                InvestigationRun.status == "running",
                InvestigationRun.lease_owner == lease_owner,
                InvestigationRun.lease_expires_at > now,
            )
            .with_for_update()
        )
        if run is None:
            return False

        report_record = InvestigationReportRecord(
            run_id=run.id,
            incident_id=incident_id,
            summary=validated.report.summary,
            overall_confidence=validated.report.overall_confidence,
            report_json=validated.report_dict,
            report_hash=validated.report_hash,
            cited_evidence_ids=validated.cited_evidence_ids,
            grounding_status=validated.grounding_status,
            schema_version=validated.report.schema_version,
            created_at=now,
        )
        session.add(report_record)
        session.flush()

        findings: list[InvestigationFinding] = []
        for idx, fact in enumerate(validated.report.observed_facts):
            findings.append(
                InvestigationFinding(
                    report_id=report_record.id,
                    incident_id=incident_id,
                    kind="observed_fact",
                    ordinal=idx,
                    statement=fact.statement,
                    confidence=None,
                    evidence_ids=[str(eid) for eid in fact.evidence_ids],
                )
            )
        for idx, hyp in enumerate(validated.report.hypotheses):
            findings.append(
                InvestigationFinding(
                    report_id=report_record.id,
                    incident_id=incident_id,
                    kind="hypothesis",
                    ordinal=idx,
                    statement=hyp.statement,
                    confidence=hyp.confidence,
                    evidence_ids=[str(eid) for eid in hyp.supporting_evidence_ids],
                )
            )
        for idx, factor in enumerate(validated.report.contributing_factors):
            findings.append(
                InvestigationFinding(
                    report_id=report_record.id,
                    incident_id=incident_id,
                    kind="contributing_factor",
                    ordinal=idx,
                    statement=factor.factor,
                    confidence=factor.confidence,
                    evidence_ids=[str(eid) for eid in factor.evidence_ids],
                )
            )
        for idx, step in enumerate(validated.report.diagnostic_next_steps):
            findings.append(
                InvestigationFinding(
                    report_id=report_record.id,
                    incident_id=incident_id,
                    kind="diagnostic_step",
                    ordinal=idx,
                    statement=step.step,
                    confidence=None,
                    evidence_ids=[],
                )
            )
        session.add_all(findings)

        run.status = run_status
        run.validation_attempts = validation_attempts
        run.prompt_bytes = prompt_bytes
        run.response_bytes = response_bytes
        run.latency_ms = latency_ms
        run.error_code = None
        run.error_summary = None
        run.lease_owner = None
        run.lease_expires_at = None
        run.completed_at = now
        run.updated_at = now

        action = "investigation.completed" if run_status == "completed" else "investigation.completed_limited"
        session.add(
            AuditEvent(
                incident_id=incident_id,
                actor="investigation-service",
                action=action,
                occurred_at=now,
                correlation_id=str(run.id),
                payload_hash=validated.report_hash,
            )
        )
        return True

    def record_failure(
        self,
        session: Session,
        *,
        run_id: UUID,
        incident_id: UUID,
        lease_owner: str,
        status: InvestigationRunStatus,
        error_code: str,
        error_summary: str,
        prompt_bytes: int = 0,
        response_bytes: int = 0,
        latency_ms: int | None = None,
        validation_attempts: int = 0,
    ) -> bool:
        """Persist a retryable or terminal investigation failure (lease-guarded)."""
        now = session.execute(select(func.now())).scalar_one()
        run = session.scalar(
            select(InvestigationRun)
            .where(
                InvestigationRun.id == run_id,
                InvestigationRun.status == "running",
                InvestigationRun.lease_owner == lease_owner,
                InvestigationRun.lease_expires_at > now,
            )
            .with_for_update()
        )
        if run is None:
            return False

        clean_summary, _ = sanitize_text(error_summary, 1024)
        run.status = status
        run.validation_attempts = validation_attempts
        run.prompt_bytes = prompt_bytes
        run.response_bytes = response_bytes
        run.latency_ms = latency_ms
        run.error_code = error_code[:64]
        run.error_summary = clean_summary or error_code[:64]
        run.lease_owner = None
        run.lease_expires_at = None
        run.updated_at = now
        if status in TERMINAL_INVESTIGATION_STATUSES:
            run.completed_at = now

        session.add(
            AuditEvent(
                incident_id=incident_id,
                actor="investigation-service",
                action="investigation.failed",
                occurred_at=now,
                correlation_id=str(run.id),
                payload_hash=hashlib.sha256(
                    json.dumps(
                        {"run_id": str(run.id), "status": status, "error_code": error_code[:64]},
                        sort_keys=True,
                    ).encode("utf-8")
                ).hexdigest(),
            )
        )
        return True

    def list_runs_for_incident(
        self, session: Session, incident_id: UUID, *, limit: int = 20, offset: int = 0
    ) -> list[InvestigationRun]:
        return list(
            session.scalars(
                select(InvestigationRun)
                .where(InvestigationRun.incident_id == incident_id)
                .order_by(InvestigationRun.created_at.desc(), InvestigationRun.id.desc())
                .offset(max(0, offset))
                .limit(max(1, min(limit, 100)))
            ).all()
        )

    def get_latest_run_with_report(
        self, session: Session, incident_id: UUID
    ) -> tuple[InvestigationRun | None, InvestigationReportRecord | None, list[InvestigationFinding]]:
        run = session.scalar(
            select(InvestigationRun)
            .where(InvestigationRun.incident_id == incident_id)
            .order_by(InvestigationRun.created_at.desc(), InvestigationRun.id.desc())
            .limit(1)
        )
        if run is None:
            return None, None, []
        return self._load_report_bundle(session, run)

    def get_run_with_report(
        self, session: Session, run_id: UUID
    ) -> tuple[InvestigationRun | None, InvestigationReportRecord | None, list[InvestigationFinding]]:
        run = session.get(InvestigationRun, run_id)
        if run is None:
            return None, None, []
        return self._load_report_bundle(session, run)

    @staticmethod
    def _load_report_bundle(
        session: Session, run: InvestigationRun
    ) -> tuple[InvestigationRun, InvestigationReportRecord | None, list[InvestigationFinding]]:
        report = session.scalar(
            select(InvestigationReportRecord).where(InvestigationReportRecord.run_id == run.id)
        )
        if report is None:
            return run, None, []
        findings = list(
            session.scalars(
                select(InvestigationFinding)
                .where(InvestigationFinding.report_id == report.id)
                .order_by(InvestigationFinding.kind.asc(), InvestigationFinding.ordinal.asc())
            ).all()
        )
        return run, report, findings
