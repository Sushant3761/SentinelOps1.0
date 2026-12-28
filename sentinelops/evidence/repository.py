"""PostgreSQL repository for evidence collection runs, items, and audit events."""

import hashlib
import json
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from sentinelops.database.models import (
    AuditEvent,
    EventRecord,
    EvidenceCollectionRun,
    EvidenceItem,
    Incident,
)
from sentinelops.evidence.contracts import (
    NormalizedEvidenceItem,
    RunStatus,
    VALID_INCIDENT_EVIDENCE_TRANSITIONS,
)

TERMINAL_RUN_STATUSES = frozenset({"complete", "unsupported"})
SUCCESSFUL_ITEM_STATUSES = frozenset({"collected", "empty"})


@dataclass(frozen=True)
class ClaimRunResult:
    run_id: UUID
    incident_id: UUID
    status: str
    already_terminal: bool
    attempts: int
    completed_collector_ids: frozenset[str]


class EvidenceRepository:
    def claim_run(
        self,
        session: Session,
        *,
        incident_id: UUID,
        event_record_id: UUID,
        idempotency_key: str,
        requested_collectors: int,
    ) -> ClaimRunResult:
        """Atomically create or claim an evidence collection run inside caller's TX."""
        now = session.execute(select(func.now())).scalar_one()
        stmt = (
            insert(EvidenceCollectionRun)
            .values(
                incident_id=incident_id,
                event_record_id=event_record_id,
                idempotency_key=idempotency_key,
                status="pending",
                requested_collectors=requested_collectors,
            )
            .on_conflict_do_nothing(constraint="uq_evidence_runs_idempotency_key")
            .returning(EvidenceCollectionRun.id)
        )
        session.execute(stmt)

        run = session.scalar(
            select(EvidenceCollectionRun)
            .where(EvidenceCollectionRun.idempotency_key == idempotency_key)
            .with_for_update()
        )
        if run is None:
            raise RuntimeError("evidence collection run disappeared during claim")

        completed_collectors = frozenset(
            session.scalars(
                select(EvidenceItem.collector_id).where(
                    EvidenceItem.run_id == run.id,
                    EvidenceItem.status.in_(SUCCESSFUL_ITEM_STATUSES),
                )
            ).all()
        )

        if run.status in TERMINAL_RUN_STATUSES:
            return ClaimRunResult(
                run_id=run.id,
                incident_id=run.incident_id,
                status=run.status,
                already_terminal=True,
                attempts=run.attempts,
                completed_collector_ids=completed_collectors,
            )

        run.status = "collecting"
        run.attempts += 1
        run.requested_collectors = requested_collectors
        run.started_at = run.started_at or now
        run.updated_at = now

        incident = session.scalar(
            select(Incident).where(Incident.id == incident_id).with_for_update()
        )
        if incident is not None and "collecting_evidence" in VALID_INCIDENT_EVIDENCE_TRANSITIONS.get(
            incident.status, frozenset()
        ):
            incident.status = "collecting_evidence"
            incident.version += 1
            incident.updated_at = now

        session.add(
            AuditEvent(
                incident_id=incident_id,
                actor="evidence-collector",
                action="evidence.collection_started",
                occurred_at=now,
                correlation_id=str(run.id),
                payload_hash=hashlib.sha256(
                    json.dumps(
                        {"run_id": str(run.id), "attempt": run.attempts, "requested": requested_collectors},
                        sort_keys=True,
                    ).encode("utf-8")
                ).hexdigest(),
            )
        )

        return ClaimRunResult(
            run_id=run.id,
            incident_id=run.incident_id,
            status=run.status,
            already_terminal=False,
            attempts=run.attempts,
            completed_collector_ids=completed_collectors,
        )

    def upsert_item(self, session: Session, item: NormalizedEvidenceItem) -> None:
        """Idempotently store an evidence item without overwriting good data with a failure."""
        now = session.execute(select(func.now())).scalar_one()
        insert_stmt = insert(EvidenceItem).values(
            id=item.id,
            incident_id=item.incident_id,
            run_id=item.run_id,
            dedupe_key=item.dedupe_key,
            evidence_type=item.evidence_type,
            provider=item.provider,
            collector_id=item.collector_id,
            collector_version=item.collector_version,
            resource_ref=item.resource_ref,
            status=item.status,
            collected_at=now,
            observation_start=item.observation_start,
            observation_end=item.observation_end,
            payload_json=item.payload,
            payload_hash=item.payload_hash,
            truncated=item.truncated,
            error_code=item.error_code,
            error_message=item.error_message,
            provenance_json=item.provenance,
        )
        # Only replace an existing row if it was NOT already collected/empty.
        upsert_stmt = insert_stmt.on_conflict_do_update(
            constraint="uq_evidence_items_dedupe_key",
            set_={
                "status": insert_stmt.excluded.status,
                "collected_at": insert_stmt.excluded.collected_at,
                "payload_json": insert_stmt.excluded.payload_json,
                "payload_hash": insert_stmt.excluded.payload_hash,
                "truncated": insert_stmt.excluded.truncated,
                "error_code": insert_stmt.excluded.error_code,
                "error_message": insert_stmt.excluded.error_message,
                "provenance_json": insert_stmt.excluded.provenance_json,
            },
            where=EvidenceItem.status.notin_(SUCCESSFUL_ITEM_STATUSES),
        )
        session.execute(upsert_stmt)

    def finalize_run(
        self,
        session: Session,
        *,
        run_id: UUID,
        incident_id: UUID,
        event_record_id: UUID,
        run_status: RunStatus,
        incident_status: str | None,
        event_processing_status: str,
        succeeded_collectors: int,
        failed_collectors: int,
        error_summary: str | None,
        items: list[NormalizedEvidenceItem],
    ) -> None:
        """Persist items, run outcome, incident status, event status, and audit record atomically."""
        now = session.execute(select(func.now())).scalar_one()
        for item in items:
            self.upsert_item(session, item)

        run = session.scalar(
            select(EvidenceCollectionRun)
            .where(EvidenceCollectionRun.id == run_id)
            .with_for_update()
        )
        if run is None:
            raise RuntimeError("evidence collection run disappeared before finalize")

        run.status = run_status
        run.succeeded_collectors = succeeded_collectors
        run.failed_collectors = failed_collectors
        run.error_summary = error_summary[:1024] if error_summary else None
        run.updated_at = now
        if run_status in {"complete", "unsupported", "partial", "failed"}:
            run.completed_at = now if run_status in TERMINAL_RUN_STATUSES or incident_status else None

        if incident_status is not None:
            incident = session.scalar(
                select(Incident).where(Incident.id == incident_id).with_for_update()
            )
            if incident is not None and incident_status in VALID_INCIDENT_EVIDENCE_TRANSITIONS.get(
                incident.status, frozenset()
            ):
                incident.status = incident_status
                incident.version += 1
                incident.updated_at = now

        event_record = session.scalar(
            select(EventRecord).where(EventRecord.id == event_record_id).with_for_update()
        )
        if event_record is not None:
            event_record.processing_status = event_processing_status

        action_map = {
            "complete": "evidence.collection_completed",
            "partial": "evidence.collection_partial",
            "failed": "evidence.collection_failed",
            "unsupported": "evidence.collection_unsupported",
        }
        digest = hashlib.sha256(
            json.dumps(
                {
                    "run_id": str(run_id),
                    "status": run_status,
                    "succeeded": succeeded_collectors,
                    "failed": failed_collectors,
                    "item_hashes": sorted(i.payload_hash for i in items),
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        session.add(
            AuditEvent(
                incident_id=incident_id,
                actor="evidence-collector",
                action=action_map.get(run_status, "evidence.collection_updated"),
                occurred_at=now,
                correlation_id=str(run_id),
                payload_hash=digest,
            )
        )

    def incident_exists(self, session: Session, incident_id: UUID) -> bool:
        """Check incident existence via a single PK lookup without loading the full row or runs."""
        return (
            session.scalar(select(Incident.id).where(Incident.id == incident_id).limit(1))
            is not None
        )

    def get_incident(self, session: Session, incident_id: UUID) -> tuple[Incident | None, EvidenceCollectionRun | None]:
        incident = session.get(Incident, incident_id)
        if incident is None:
            return None, None
        latest_run = session.scalar(
            select(EvidenceCollectionRun)
            .where(EvidenceCollectionRun.incident_id == incident_id)
            .order_by(EvidenceCollectionRun.created_at.desc())
            .limit(1)
        )
        return incident, latest_run

    def list_evidence(
        self, session: Session, incident_id: UUID, *, limit: int = 50, offset: int = 0
    ) -> list[EvidenceItem]:
        bounded_limit = max(1, min(limit, 200))
        bounded_offset = max(0, offset)
        return list(
            session.scalars(
                select(EvidenceItem)
                .where(EvidenceItem.incident_id == incident_id)
                .order_by(EvidenceItem.collected_at.asc(), EvidenceItem.id.asc())
                .offset(bounded_offset)
                .limit(bounded_limit)
            ).all()
        )
