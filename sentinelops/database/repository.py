"""Transactional incident repository; PostgreSQL constraints arbitrate races."""

from dataclasses import dataclass
import json
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from sentinelops.database.models import EventRecord, Incident, OutboxMessage
from sentinelops.incidents.schemas import IncidentCreateRequest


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
