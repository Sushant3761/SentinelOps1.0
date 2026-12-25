"""Create incident, event record and audit event tables."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("incidents",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("source", sa.String(128), nullable=False), sa.Column("source_event_id", sa.String(256), nullable=False),
        sa.Column("dedupe_key", sa.String(64), nullable=False), sa.Column("account_id", sa.String(12), nullable=False),
        sa.Column("region", sa.String(32), nullable=False), sa.Column("alarm_name", sa.String(256), nullable=False),
        sa.Column("resource_ref", sa.String(1024), nullable=False), sa.Column("severity", sa.String(32), nullable=False),
        sa.Column("status", sa.String(32), server_default="received", nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("dedupe_key", name="uq_incidents_dedupe_key"))
    op.create_table("event_records",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("incident_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("incidents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("provider_event_id", sa.String(256), nullable=False), sa.Column("event_source", sa.String(128), nullable=False),
        sa.Column("dedupe_key", sa.String(64), nullable=False), sa.Column("received_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("event_timestamp", sa.DateTime(timezone=True), nullable=False), sa.Column("processing_status", sa.String(32), server_default="received", nullable=False),
        sa.UniqueConstraint("dedupe_key", name="uq_event_records_dedupe_key"))
    op.create_index("ix_event_records_incident_id", "event_records", ["incident_id"])
    op.create_table("audit_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("incident_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("incidents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("actor", sa.String(256), nullable=False), sa.Column("action", sa.String(128), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("correlation_id", sa.String(256)), sa.Column("payload_hash", sa.String(64), nullable=False))
    op.create_index("ix_audit_events_incident_occurred", "audit_events", ["incident_id", "occurred_at"])


def downgrade() -> None:
    op.drop_table("audit_events")
    op.drop_index("ix_event_records_incident_id", table_name="event_records")
    op.drop_table("event_records")
    op.drop_table("incidents")
