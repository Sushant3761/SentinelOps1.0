"""Add evidence collection runs and evidence items tables."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0004_evidence_collection"
down_revision = "0003_local_queue_leases"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "evidence_collection_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("incidents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "event_record_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("event_records.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("idempotency_key", sa.String(64), nullable=False),
        sa.Column("status", sa.String(24), server_default="pending", nullable=False),
        sa.Column("requested_collectors", sa.Integer(), server_default="0", nullable=False),
        sa.Column("succeeded_collectors", sa.Integer(), server_default="0", nullable=False),
        sa.Column("failed_collectors", sa.Integer(), server_default="0", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("error_summary", sa.String(1024)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("idempotency_key", name="uq_evidence_runs_idempotency_key"),
    )
    op.create_index("ix_evidence_runs_incident_status", "evidence_collection_runs", ["incident_id", "status"])

    op.create_table(
        "evidence_items",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("incidents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "run_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("evidence_collection_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("dedupe_key", sa.String(64), nullable=False),
        sa.Column("evidence_type", sa.String(64), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("collector_id", sa.String(128), nullable=False),
        sa.Column("collector_version", sa.String(32), nullable=False),
        sa.Column("resource_ref", sa.String(1024), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("collected_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("observation_start", sa.DateTime(timezone=True)),
        sa.Column("observation_end", sa.DateTime(timezone=True)),
        sa.Column("payload_json", postgresql.JSONB(), nullable=False),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("truncated", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("error_code", sa.String(64)),
        sa.Column("error_message", sa.String(1024)),
        sa.Column("provenance_json", postgresql.JSONB(), nullable=False),
        sa.UniqueConstraint("dedupe_key", name="uq_evidence_items_dedupe_key"),
    )
    op.create_index("ix_evidence_items_incident_collected", "evidence_items", ["incident_id", "collected_at"])
    op.create_index("ix_evidence_items_run_id", "evidence_items", ["run_id"])
    op.create_index("ix_evidence_items_type", "evidence_items", ["evidence_type"])


def downgrade() -> None:
    op.drop_index("ix_evidence_items_type", table_name="evidence_items")
    op.drop_index("ix_evidence_items_run_id", table_name="evidence_items")
    op.drop_index("ix_evidence_items_incident_collected", table_name="evidence_items")
    op.drop_table("evidence_items")
    op.drop_index("ix_evidence_runs_incident_status", table_name="evidence_collection_runs")
    op.drop_table("evidence_collection_runs")
