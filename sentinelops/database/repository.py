"""Transactional incident repository; PostgreSQL constraints arbitrate races."""

from dataclasses import dataclass
import json
from typing import Any
from uuid import UUID

from sqlalchemy import case, func, literal_column, or_, select, union_all
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from sentinelops.database.models import (
    EventRecord,
    EvidenceCollectionRun,
    EvidenceItem,
    Incident,
    InvestigationReportRecord,
    InvestigationRun,
    LocalQueueMessage,
    OutboxMessage,
)
from sentinelops.incidents.schemas import (
    ALLOWED_INCIDENT_SEVERITIES,
    ALLOWED_INCIDENT_SORT_BY,
    ALLOWED_INCIDENT_STATUSES,
    ALLOWED_SORT_ORDERS,
    SEVERITY_RANK,
    IncidentCreateRequest,
)

_SEVERITY_ORDER_EXPR = case(
    (Incident.severity == "critical", SEVERITY_RANK["critical"]),
    (Incident.severity == "high", SEVERITY_RANK["high"]),
    (Incident.severity == "medium", SEVERITY_RANK["medium"]),
    (Incident.severity == "low", SEVERITY_RANK["low"]),
    else_=SEVERITY_RANK["unknown"],
)

_INCIDENT_SORT_COLUMNS = {
    "opened_at": Incident.opened_at,
    "updated_at": Incident.updated_at,
    "severity": _SEVERITY_ORDER_EXPR,
    "status": Incident.status,
    "alarm_name": Incident.alarm_name,
}


def _escape_like(value: str) -> str:
    """Escape SQL LIKE wildcards so user search strings match literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@dataclass(frozen=True)
class CreateIncidentResult:
    incident_id: UUID
    duplicate: bool


class IncidentRepository:
    def create_from_event(self, session: Session, request: IncidentCreateRequest) -> CreateIncidentResult:
        event = request.event
        with session.begin():
            statement = (
                insert(Incident)
                .values(
                    source=event.source, source_event_id=event.event_id,
                    dedupe_key=request.idempotency_key, account_id=event.account_id,
                    region=event.region, alarm_name=event.alarm_name,
                    resource_ref=event.resource_identifier, severity=event.severity,
                )
                .on_conflict_do_nothing(constraint="uq_incidents_dedupe_key")
                .returning(Incident.id)
            )
            created_id = session.execute(statement).scalar_one_or_none()
            if created_id is None:
                existing_id = session.scalar(select(Incident.id).where(Incident.dedupe_key == request.idempotency_key))
                if existing_id is None:
                    raise RuntimeError("conflicting incident disappeared before it could be retrieved")
                return CreateIncidentResult(existing_id, True)
            session.add(EventRecord(
                incident_id=created_id, provider_event_id=event.event_id,
                event_source=event.source, dedupe_key=request.idempotency_key,
                event_timestamp=event.occurred_at, processing_status="accepted",
            ))
            session.add(OutboxMessage(
                incident_id=created_id,
                dedupe_key=request.idempotency_key,
                payload=json.dumps({"schema_version": 1, "event": event.model_dump(mode="json"), "deduplication_key": request.idempotency_key}, sort_keys=True),
            ))
            return CreateIncidentResult(created_id, False)

    def get_processing_state(
        self, session: Session, incident: Incident
    ) -> tuple[str | None, str | None, str | None]:
        """Return (event_processing_status, outbox_status, local_queue_state) in one query."""
        row = session.execute(
            select(
                EventRecord.processing_status,
                OutboxMessage.status,
                LocalQueueMessage.state,
            )
            .select_from(Incident)
            .outerjoin(EventRecord, EventRecord.dedupe_key == Incident.dedupe_key)
            .outerjoin(OutboxMessage, OutboxMessage.dedupe_key == Incident.dedupe_key)
            .outerjoin(LocalQueueMessage, LocalQueueMessage.outbox_id == OutboxMessage.id)
            .where(Incident.id == incident.id)
            .limit(1)
        ).first()
        if row is None:
            return None, None, None
        return row[0], row[1], row[2]

    def get_incident_operational_summary(
        self, session: Session, incident: Incident
    ) -> dict[str, Any]:
        """Return safe operational pipeline state without exposing payloads or internal errors."""
        processing_status, outbox_status, queue_status = self.get_processing_state(session, incident)
        evidence_item_count = int(
            session.scalar(
                select(func.count(EvidenceItem.id)).where(EvidenceItem.incident_id == incident.id)
            )
            or 0
        )
        inv_row = session.execute(
            select(
                InvestigationRun.status,
                InvestigationReportRecord.id,
            )
            .outerjoin(
                InvestigationReportRecord,
                InvestigationReportRecord.run_id == InvestigationRun.id,
            )
            .where(InvestigationRun.incident_id == incident.id)
            .order_by(InvestigationRun.created_at.desc(), InvestigationRun.id.desc())
            .limit(1)
        ).first()
        return {
            "processing_status": processing_status,
            "outbox_status": outbox_status,
            "queue_status": queue_status,
            "evidence_item_count": evidence_item_count,
            "latest_investigation_status": inv_row[0] if inv_row is not None else None,
            "has_investigation_report": bool(inv_row is not None and inv_row[1] is not None),
        }

    def list_incidents(
        self,
        session: Session,
        *,
        limit: int = 20,
        offset: int = 0,
        status: str | None = None,
        severity: str | None = None,
        query: str | None = None,
        sort_by: str = "opened_at",
        sort_order: str = "desc",
        include_total: bool = True,
    ) -> tuple[list[dict[str, Any]], int]:
        """List incidents with validated filtering, sorting, LIKE-escaped search, and pagination."""
        if sort_by not in ALLOWED_INCIDENT_SORT_BY:
            raise ValueError(f"Unsupported sort_by field: {sort_by!r}")
        if sort_order not in ALLOWED_SORT_ORDERS:
            raise ValueError(f"Unsupported sort_order: {sort_order!r}")

        filters = []
        if status is not None and status.strip():
            normalized_status = status.strip()
            if normalized_status not in ALLOWED_INCIDENT_STATUSES:
                raise ValueError(f"Unsupported status filter: {normalized_status!r}")
            filters.append(Incident.status == normalized_status)
        if severity is not None and severity.strip():
            normalized_severity = severity.strip()
            if normalized_severity not in ALLOWED_INCIDENT_SEVERITIES:
                raise ValueError(f"Unsupported severity filter: {normalized_severity!r}")
            filters.append(Incident.severity == normalized_severity)
        if query and query.strip():
            pattern = f"%{_escape_like(query.strip())}%"
            filters.append(
                or_(
                    Incident.alarm_name.ilike(pattern, escape="\\"),
                    Incident.resource_ref.ilike(pattern, escape="\\"),
                    Incident.source_event_id.ilike(pattern, escape="\\"),
                    Incident.region.ilike(pattern, escape="\\"),
                    Incident.account_id.ilike(pattern, escape="\\"),
                )
            )

        total = 0
        if include_total:
            count_stmt = select(func.count(Incident.id))
            if filters:
                count_stmt = count_stmt.where(*filters)
            total = int(session.scalar(count_stmt) or 0)

        order_col = _INCIDENT_SORT_COLUMNS[sort_by]
        primary_order = order_col.asc() if sort_order == "asc" else order_col.desc()
        tie_order = Incident.id.asc() if sort_order == "asc" else Incident.id.desc()

        stmt = (
            select(
                Incident,
                EventRecord.processing_status,
                OutboxMessage.status.label("outbox_status"),
                LocalQueueMessage.state.label("queue_status"),
            )
            .outerjoin(EventRecord, EventRecord.dedupe_key == Incident.dedupe_key)
            .outerjoin(OutboxMessage, OutboxMessage.dedupe_key == Incident.dedupe_key)
            .outerjoin(LocalQueueMessage, LocalQueueMessage.outbox_id == OutboxMessage.id)
        )
        if filters:
            stmt = stmt.where(*filters)
        stmt = (
            stmt.order_by(primary_order, tie_order)
            .offset(max(0, offset))
            .limit(max(1, min(limit, 100)))
        )

        items: list[dict[str, Any]] = []
        for incident, processing_status, outbox_status, queue_status in session.execute(stmt).all():
            items.append(
                {
                    "id": str(incident.id),
                    "source": incident.source,
                    "source_event_id": incident.source_event_id,
                    "deduplication_key": incident.dedupe_key,
                    "account_id": incident.account_id,
                    "region": incident.region,
                    "alarm_name": incident.alarm_name,
                    "resource_ref": incident.resource_ref,
                    "severity": incident.severity,
                    "status": incident.status,
                    "version": incident.version,
                    "processing_status": processing_status,
                    "outbox_status": outbox_status,
                    "queue_status": queue_status,
                    "opened_at": incident.opened_at.isoformat(),
                    "updated_at": incident.updated_at.isoformat(),
                }
            )
        return items, total

    def get_dashboard_summary(
        self, session: Session, *, recent_limit: int = 5
    ) -> dict[str, Any]:
        """Return real aggregate incident, pipeline, evidence, and investigation counts in 2 queries."""
        agg_stmt = union_all(
            select(
                literal_column("'status'").label("metric"),
                Incident.status.label("key"),
                func.count(Incident.id).label("cnt"),
            ).group_by(Incident.status),
            select(
                literal_column("'severity'").label("metric"),
                Incident.severity.label("key"),
                func.count(Incident.id).label("cnt"),
            ).group_by(Incident.severity),
            select(
                literal_column("'outbox'").label("metric"),
                OutboxMessage.status.label("key"),
                func.count(OutboxMessage.id).label("cnt"),
            ).group_by(OutboxMessage.status),
            select(
                literal_column("'queue'").label("metric"),
                LocalQueueMessage.state.label("key"),
                func.count(LocalQueueMessage.id).label("cnt"),
            ).group_by(LocalQueueMessage.state),
            select(
                literal_column("'event'").label("metric"),
                EventRecord.processing_status.label("key"),
                func.count(EventRecord.id).label("cnt"),
            ).group_by(EventRecord.processing_status),
            select(
                literal_column("'evidence_run'").label("metric"),
                EvidenceCollectionRun.status.label("key"),
                func.count(EvidenceCollectionRun.id).label("cnt"),
            ).group_by(EvidenceCollectionRun.status),
            select(
                literal_column("'evidence_item'").label("metric"),
                literal_column("NULL::varchar").label("key"),
                func.count(EvidenceItem.id).label("cnt"),
            ),
            select(
                literal_column("'investigation_run'").label("metric"),
                InvestigationRun.status.label("key"),
                func.count(InvestigationRun.id).label("cnt"),
            ).group_by(InvestigationRun.status),
            select(
                literal_column("'investigation_report'").label("metric"),
                literal_column("NULL::varchar").label("key"),
                func.count(InvestigationReportRecord.id).label("cnt"),
            ),
        )

        by_status: dict[str, int] = {}
        by_severity: dict[str, int] = {}
        outbox_by_status: dict[str, int] = {}
        queue_by_state: dict[str, int] = {}
        events_by_processing: dict[str, int] = {}
        evidence_runs_by_status: dict[str, int] = {}
        evidence_items_total = 0
        investigation_runs_by_status: dict[str, int] = {}
        investigation_reports_total = 0

        grouped_buckets = {
            "status": by_status,
            "severity": by_severity,
            "outbox": outbox_by_status,
            "queue": queue_by_state,
            "event": events_by_processing,
            "evidence_run": evidence_runs_by_status,
            "investigation_run": investigation_runs_by_status,
        }
        for metric, key, count in session.execute(agg_stmt).all():
            int_count = int(count)
            bucket = grouped_buckets.get(metric)
            if bucket is not None:
                bucket[key] = int_count
            elif metric == "evidence_item":
                evidence_items_total = int_count
            elif metric == "investigation_report":
                investigation_reports_total = int_count

        total_incidents = sum(by_status.values())
        evidence_runs_total = sum(evidence_runs_by_status.values())
        investigation_runs_total = sum(investigation_runs_by_status.values())
        recent, _ = self.list_incidents(
            session,
            limit=max(1, min(recent_limit, 20)),
            offset=0,
            include_total=False,
        )
        return {
            "total_incidents": total_incidents,
            "by_status": by_status,
            "by_severity": by_severity,
            "outbox_by_status": outbox_by_status,
            "queue_by_state": queue_by_state,
            "events_by_processing_status": events_by_processing,
            "evidence_runs_total": evidence_runs_total,
            "evidence_runs_by_status": evidence_runs_by_status,
            "evidence_items_total": evidence_items_total,
            "investigation_runs_total": investigation_runs_total,
            "investigation_runs_by_status": investigation_runs_by_status,
            "investigation_reports_total": investigation_reports_total,
            "recent_incidents": recent,
        }
