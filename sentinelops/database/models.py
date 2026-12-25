"""Relational persistence models for incidents and their event/audit records."""

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Incident(Base):
    __tablename__ = "incidents"
    __table_args__ = (UniqueConstraint("dedupe_key", name="uq_incidents_dedupe_key"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source: Mapped[str] = mapped_column(String(128), nullable=False)
    source_event_id: Mapped[str] = mapped_column(String(256), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(64), nullable=False)
    account_id: Mapped[str] = mapped_column(String(12), nullable=False)
    region: Mapped[str] = mapped_column(String(32), nullable=False)
    alarm_name: Mapped[str] = mapped_column(String(256), nullable=False)
    resource_ref: Mapped[str] = mapped_column(String(1024), nullable=False)
    severity: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="received", server_default="received")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    events: Mapped[list["EventRecord"]] = relationship(back_populates="incident", cascade="all, delete-orphan")
    audit_events: Mapped[list["AuditEvent"]] = relationship(back_populates="incident", cascade="all, delete-orphan")


class EventRecord(Base):
    __tablename__ = "event_records"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_event_records_dedupe_key"),
        Index("ix_event_records_incident_id", "incident_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    incident_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("incidents.id", ondelete="CASCADE"), nullable=False)
    provider_event_id: Mapped[str] = mapped_column(String(256), nullable=False)
    event_source: Mapped[str] = mapped_column(String(128), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(64), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    event_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    processing_status: Mapped[str] = mapped_column(String(32), nullable=False, default="received", server_default="received")
    incident: Mapped[Incident] = relationship(back_populates="events")


class AuditEvent(Base):
    __tablename__ = "audit_events"
    __table_args__ = (Index("ix_audit_events_incident_occurred", "incident_id", "occurred_at"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    incident_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("incidents.id", ondelete="CASCADE"), nullable=False)
    actor: Mapped[str] = mapped_column(String(256), nullable=False)
    action: Mapped[str] = mapped_column(String(128), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    correlation_id: Mapped[str | None] = mapped_column(String(256))
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    incident: Mapped[Incident] = relationship(back_populates="audit_events")


class OutboxMessage(Base):
    __tablename__ = "outbox_messages"
    __table_args__ = (Index("ix_outbox_status_created", "status", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    incident_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("incidents.id", ondelete="CASCADE"), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_owner: Mapped[str | None] = mapped_column(String(128))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_error: Mapped[str | None] = mapped_column(String(1024))


class LocalQueueMessage(Base):
    __tablename__ = "local_queue_messages"
    __table_args__ = (
        UniqueConstraint("outbox_id", name="uq_local_queue_outbox_id"),
        Index("ix_local_queue_state_visible", "state", "available_at", "lease_expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    outbox_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("outbox_messages.id", ondelete="CASCADE"), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    lease_owner: Mapped[str | None] = mapped_column(String(128))
    lease_token: Mapped[str | None] = mapped_column(String(36))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(1024))


class EvidenceCollectionRun(Base):
    __tablename__ = "evidence_collection_runs"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_evidence_runs_idempotency_key"),
        Index("ix_evidence_runs_incident_status", "incident_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    incident_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("incidents.id", ondelete="CASCADE"), nullable=False
    )
    event_record_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("event_records.id", ondelete="CASCADE"), nullable=False
    )
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending", server_default="pending")
    requested_collectors: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    succeeded_collectors: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    failed_collectors: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_summary: Mapped[str | None] = mapped_column(String(1024))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class EvidenceItem(Base):
    __tablename__ = "evidence_items"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_evidence_items_dedupe_key"),
        Index("ix_evidence_items_incident_collected", "incident_id", "collected_at"),
        Index("ix_evidence_items_run_id", "run_id"),
        Index("ix_evidence_items_type", "evidence_type"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    incident_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("incidents.id", ondelete="CASCADE"), nullable=False
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("evidence_collection_runs.id", ondelete="CASCADE"), nullable=False
    )
    dedupe_key: Mapped[str] = mapped_column(String(64), nullable=False)
    evidence_type: Mapped[str] = mapped_column(String(64), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    collector_id: Mapped[str] = mapped_column(String(128), nullable=False)
    collector_version: Mapped[str] = mapped_column(String(32), nullable=False)
    resource_ref: Mapped[str] = mapped_column(String(1024), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    collected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    observation_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    observation_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payload_json: Mapped[dict] = mapped_column(JSONB, nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    truncated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(String(1024))
    provenance_json: Mapped[dict] = mapped_column(JSONB, nullable=False)


class InvestigationRun(Base):
    __tablename__ = "investigation_runs"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_investigation_runs_idempotency_key"),
        UniqueConstraint("id", "incident_id", name="uq_investigation_runs_id_incident"),
        CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'completed_limited', "
            "'failed_retryable', 'failed_validation', 'failed')",
            name="ck_investigation_runs_status",
        ),
        CheckConstraint(
            "evidence_completeness IN ('complete', 'partial', 'failed', 'unsupported', 'missing')",
            name="ck_investigation_runs_completeness",
        ),
        CheckConstraint("attempts >= 0", name="ck_investigation_runs_attempts_non_negative"),
        CheckConstraint(
            "validation_attempts >= 0", name="ck_investigation_runs_validation_attempts_non_negative"
        ),
        CheckConstraint("prompt_bytes >= 0", name="ck_investigation_runs_prompt_bytes_non_negative"),
        CheckConstraint("response_bytes >= 0", name="ck_investigation_runs_response_bytes_non_negative"),
        CheckConstraint(
            "latency_ms IS NULL OR latency_ms >= 0", name="ck_investigation_runs_latency_non_negative"
        ),
        Index("ix_investigation_runs_incident_created", "incident_id", "created_at"),
        Index("ix_investigation_runs_status_lease", "status", "lease_expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    incident_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("incidents.id", ondelete="CASCADE"), nullable=False
    )
    evidence_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("evidence_collection_runs.id", ondelete="SET NULL")
    )
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    evidence_completeness: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending", server_default="pending")
    provider_id: Mapped[str] = mapped_column(String(64), nullable=False)
    model_id: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False)
    schema_version: Mapped[str] = mapped_column(String(32), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    validation_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    lease_owner: Mapped[str | None] = mapped_column(String(128))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    prompt_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    response_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_summary: Mapped[str | None] = mapped_column(String(1024))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class InvestigationReportRecord(Base):
    __tablename__ = "investigation_reports"
    __table_args__ = (
        UniqueConstraint("run_id", name="uq_investigation_reports_run_id"),
        UniqueConstraint("id", "incident_id", name="uq_investigation_reports_id_incident"),
        ForeignKeyConstraint(
            ["run_id", "incident_id"],
            ["investigation_runs.id", "investigation_runs.incident_id"],
            name="fk_investigation_reports_run_incident",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "overall_confidence IN ('high', 'medium', 'low', 'insufficient_evidence')",
            name="ck_investigation_reports_confidence",
        ),
        CheckConstraint(
            "grounding_status IN ('verified', 'verified_limited')",
            name="ck_investigation_reports_grounding",
        ),
        CheckConstraint(
            "jsonb_typeof(report_json) = 'object'",
            name="ck_investigation_reports_json_object",
        ),
        CheckConstraint(
            "jsonb_typeof(cited_evidence_ids) = 'array'",
            name="ck_investigation_reports_cited_array",
        ),
        Index("ix_investigation_reports_incident_created", "incident_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("investigation_runs.id", ondelete="CASCADE"), nullable=False
    )
    incident_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("incidents.id", ondelete="CASCADE"), nullable=False
    )
    summary: Mapped[str] = mapped_column(String(2048), nullable=False)
    overall_confidence: Mapped[str] = mapped_column(String(24), nullable=False)
    report_json: Mapped[dict] = mapped_column(JSONB, nullable=False)
    report_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    cited_evidence_ids: Mapped[list] = mapped_column(JSONB, nullable=False)
    grounding_status: Mapped[str] = mapped_column(String(24), nullable=False)
    schema_version: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class InvestigationFinding(Base):
    __tablename__ = "investigation_findings"
    __table_args__ = (
        UniqueConstraint(
            "report_id", "kind", "ordinal", name="uq_investigation_findings_report_kind_ordinal"
        ),
        ForeignKeyConstraint(
            ["report_id", "incident_id"],
            ["investigation_reports.id", "investigation_reports.incident_id"],
            name="fk_investigation_findings_report_incident",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "kind IN ('observed_fact', 'hypothesis', 'contributing_factor', 'diagnostic_step')",
            name="ck_investigation_findings_kind",
        ),
        CheckConstraint("ordinal >= 0", name="ck_investigation_findings_ordinal_non_negative"),
        CheckConstraint(
            "confidence IS NULL OR confidence IN ('high', 'medium', 'low', 'insufficient_evidence')",
            name="ck_investigation_findings_confidence",
        ),
        CheckConstraint(
            "jsonb_typeof(evidence_ids) = 'array' "
            "AND (kind <> 'observed_fact' OR jsonb_array_length(evidence_ids) > 0)",
            name="ck_investigation_findings_evidence_ids",
        ),
        Index("ix_investigation_findings_report_kind", "report_id", "kind", "ordinal"),
        Index("ix_investigation_findings_incident", "incident_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    report_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("investigation_reports.id", ondelete="CASCADE"), nullable=False
    )
    incident_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("incidents.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    statement: Mapped[str] = mapped_column(String(1024), nullable=False)
    confidence: Mapped[str | None] = mapped_column(String(24))
    evidence_ids: Mapped[list] = mapped_column(JSONB, nullable=False)
