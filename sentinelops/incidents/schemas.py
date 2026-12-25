"""Incident creation and ingestion response contracts."""

from typing import Literal

from pydantic import BaseModel, ConfigDict

from sentinelops.ingestion.schemas import NormalizedOperationalEvent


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
