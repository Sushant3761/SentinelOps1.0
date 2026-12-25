"""Provider-independent contracts, typed errors, and collector protocol."""

import hashlib
import json
from datetime import datetime
from typing import Any, Literal, Protocol
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from sentinelops.ingestion.validators import validate_account_id, validate_aware_timestamp

EvidenceStatus = Literal["collected", "empty", "partial", "failed", "timeout", "unsupported"]
RunStatus = Literal["pending", "collecting", "complete", "partial", "failed", "unsupported"]
IncidentEvidenceOutcome = Literal[
    "evidence_ready",
    "evidence_partial",
    "evidence_failed",
    "evidence_unsupported",
]

VALID_INCIDENT_EVIDENCE_TRANSITIONS: dict[str, frozenset[str]] = {
    "received": frozenset({"collecting_evidence"}),
    "collecting_evidence": frozenset(
        {"evidence_ready", "evidence_partial", "evidence_failed", "evidence_unsupported"}
    ),
    "evidence_failed": frozenset({"collecting_evidence"}),
    "evidence_partial": frozenset({"collecting_evidence"}),
    "evidence_ready": frozenset(),
    "evidence_unsupported": frozenset(),
}


class EvidenceError(RuntimeError):
    """Base error for categorized evidence collection failures."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class RetryableCollectionError(EvidenceError):
    """Transient failure eligible for queue retry (e.g., throttling, 5xx, network)."""


class PermanentCollectionError(EvidenceError):
    """Non-retryable failure (e.g., access denied, invalid ARN, missing alarm)."""


class CollectionTimeoutError(RetryableCollectionError):
    """Collector exceeded its bounded deadline."""

    def __init__(self, message: str = "Collector timed out") -> None:
        super().__init__("TIMEOUT", message)


class EvidenceConfigurationError(ValueError):
    """Invalid evidence collection configuration."""


class CollectionLimits(BaseModel):
    model_config = ConfigDict(frozen=True)

    timeout_seconds: float = Field(default=10.0, gt=0, le=300)
    max_items: int = Field(default=25, ge=1, le=500)
    max_payload_bytes: int = Field(default=65536, ge=1024, le=1_048_576)
    max_string_length: int = Field(default=2048, ge=64, le=16384)


class CollectionContext(BaseModel):
    model_config = ConfigDict(frozen=True)

    incident_id: UUID
    run_id: UUID
    event_record_id: UUID
    event_id: str = Field(min_length=1, max_length=256)
    event_source: str = Field(min_length=1, max_length=128)
    account_id: str
    region: str = Field(min_length=1, max_length=32)
    alarm_name: str = Field(min_length=1, max_length=256)
    resource_ref: str = Field(min_length=1, max_length=1024)
    occurred_at: datetime
    window_start: datetime
    window_end: datetime
    correlation_id: str = Field(min_length=1, max_length=256)
    shared_data: dict[str, Any] = Field(default_factory=dict)

    @field_validator("account_id")
    @classmethod
    def _valid_account(cls, value: str) -> str:
        return validate_account_id(value)

    @field_validator("occurred_at", "window_start", "window_end")
    @classmethod
    def _aware_timestamps(cls, value: datetime) -> datetime:
        return validate_aware_timestamp(value)

    @field_validator("window_end")
    @classmethod
    def _valid_window(cls, value: datetime, info) -> datetime:
        start = info.data.get("window_start")
        if start is not None and value < start:
            raise ValueError("window_end must be >= window_start")
        return value


class CollectedEvidenceDraft(BaseModel):
    """Normalized collector output before database persistence metadata is attached."""

    model_config = ConfigDict(frozen=True)

    evidence_type: str = Field(min_length=1, max_length=64)
    provider: str = Field(min_length=1, max_length=32)
    collector_id: str = Field(min_length=1, max_length=128)
    collector_version: str = Field(min_length=1, max_length=32)
    resource_ref: str = Field(min_length=1, max_length=1024)
    observation_start: datetime | None = None
    observation_end: datetime | None = None
    status: EvidenceStatus
    payload: dict[str, Any] = Field(default_factory=dict)
    truncated: bool = False
    error_code: str | None = Field(default=None, max_length=64)
    error_message: str | None = Field(default=None, max_length=1024)
    provenance: dict[str, Any] = Field(default_factory=dict)

    @field_validator("observation_start", "observation_end")
    @classmethod
    def _aware_optional(cls, value: datetime | None) -> datetime | None:
        return None if value is None else validate_aware_timestamp(value)


class NormalizedEvidenceItem(BaseModel):
    """Fully normalized, hashed, and idempotency-keyed evidence record."""

    model_config = ConfigDict(frozen=True)

    id: UUID = Field(default_factory=uuid4)
    incident_id: UUID
    run_id: UUID
    dedupe_key: str = Field(min_length=64, max_length=64)
    evidence_type: str = Field(min_length=1, max_length=64)
    provider: str = Field(min_length=1, max_length=32)
    collector_id: str = Field(min_length=1, max_length=128)
    collector_version: str = Field(min_length=1, max_length=32)
    resource_ref: str = Field(min_length=1, max_length=1024)
    collected_at: datetime
    observation_start: datetime | None = None
    observation_end: datetime | None = None
    status: EvidenceStatus
    payload: dict[str, Any] = Field(default_factory=dict)
    payload_hash: str = Field(min_length=64, max_length=64)
    truncated: bool = False
    error_code: str | None = Field(default=None, max_length=64)
    error_message: str | None = Field(default=None, max_length=1024)
    provenance: dict[str, Any] = Field(default_factory=dict)

    @field_validator("collected_at")
    @classmethod
    def _aware_collected(cls, value: datetime) -> datetime:
        return validate_aware_timestamp(value)

    @field_validator("observation_start", "observation_end")
    @classmethod
    def _aware_optional(cls, value: datetime | None) -> datetime | None:
        return None if value is None else validate_aware_timestamp(value)


def canonical_payload_hash(payload: dict[str, Any]) -> str:
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def evidence_dedupe_key(
    *,
    incident_id: UUID,
    event_record_id: UUID,
    collector_id: str,
    collector_version: str,
    resource_ref: str,
    observation_start: datetime | None,
    observation_end: datetime | None,
) -> str:
    parts = [
        str(incident_id),
        str(event_record_id),
        collector_id,
        collector_version,
        resource_ref,
        observation_start.isoformat() if observation_start else "",
        observation_end.isoformat() if observation_end else "",
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def run_idempotency_key(
    *,
    incident_id: UUID,
    event_record_id: UUID,
    collector_ids: list[str],
    lookback_minutes: int,
    lookahead_minutes: int,
) -> str:
    parts = [
        str(incident_id),
        str(event_record_id),
        ",".join(sorted(collector_ids)),
        str(lookback_minutes),
        str(lookahead_minutes),
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


class EvidenceCollector(Protocol):
    collector_id: str
    version: str
    evidence_type: str
    provider: str

    def supports(self, context: CollectionContext) -> bool: ...
    def collect(
        self, context: CollectionContext, limits: CollectionLimits
    ) -> list[CollectedEvidenceDraft]: ...
