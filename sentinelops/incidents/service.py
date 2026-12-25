"""Incident creation port; persistence is deliberately not implemented yet."""

from dataclasses import dataclass
from typing import Protocol
from sqlalchemy.orm import Session

from sentinelops.database.repository import CreateIncidentResult, IncidentRepository
from sentinelops.incidents.schemas import IncidentCreateRequest


class IncidentService(Protocol):
    def create_from_event(self, session: Session, request: IncidentCreateRequest) -> CreateIncidentResult:
        """Create/find an incident by idempotency key and return its ID.

        The future persistence adapter must enforce uniqueness transactionally in
        PostgreSQL. An in-memory implementation is unsuitable for this guarantee.
        """


@dataclass
class PersistentIncidentService:
    repository: IncidentRepository

    def create_from_event(self, session: Session, request: IncidentCreateRequest) -> CreateIncidentResult:
        return self.repository.create_from_event(session, request)
