"""Incident creation and ingestion response contracts."""

from typing import Literal

from pydantic import BaseModel, ConfigDict

from sentinelops.ingestion.schemas import NormalizedOperationalEvent


IncidentStatusFilter = Literal[
    "received",
    "collecting_evidence",
    "evidence_ready",
    "evidence_partial",
    "evidence_failed",
    "evidence_unsupported",
]
IncidentSeverityFilter = Literal["critical", "high", "medium", "low", "unknown"]
IncidentSortBy = Literal["opened_at", "updated_at", "severity", "status", "alarm_name"]
SortOrder = Literal["asc", "desc"]

ALLOWED_INCIDENT_STATUSES: frozenset[str] = frozenset({
    "received",
    "collecting_evidence",
    "evidence_ready",
    "evidence_partial",
    "evidence_failed",
    "evidence_unsupported",
})
ALLOWED_INCIDENT_SEVERITIES: frozenset[str] = frozenset({
    "critical",
    "high",
    "medium",
    "low",
    "unknown",
})
ALLOWED_INCIDENT_SORT_BY: frozenset[str] = frozenset({
    "opened_at",
    "updated_at",
    "severity",
    "status",
    "alarm_name",
})
ALLOWED_SORT_ORDERS: frozenset[str] = frozenset({"asc", "desc"})
SEVERITY_RANK: dict[str, int] = {
    "unknown": 0,
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
}


class IncidentCreateRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    event: NormalizedOperationalEvent
    idempotency_key: str


class IngestionResponse(BaseModel):
    event_id: str
    deduplication_key: str
    incident_id: str
    status: Literal["accepted", "duplicate"]
    message: str
