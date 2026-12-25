"""Add investigation runs, reports, and normalized findings tables."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0005_investigation"
down_revision = "0004_evidence_collection"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "investigation_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("incidents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "evidence_run_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("evidence_collection_runs.id", ondelete="SET NULL"),
        ),
        sa.Column("idempotency_key", sa.String(64), nullable=False),
        sa.Column("evidence_completeness", sa.String(24), nullable=False),
        sa.Column("status", sa.String(24), server_default="pending", nullable=False),
        sa.Column("provider_id", sa.String(64), nullable=False),
        sa.Column("model_id", sa.String(128), nullable=False),
        sa.Column("prompt_version", sa.String(32), nullable=False),
        sa.Column("schema_version", sa.String(32), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("validation_attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("lease_owner", sa.String(128)),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.Column("prompt_bytes", sa.Integer(), server_default="0", nullable=False),
        sa.Column("response_bytes", sa.Integer(), server_default="0", nullable=False),
        sa.Column("latency_ms", sa.Integer()),
        sa.Column("error_code", sa.String(64)),
        sa.Column("error_summary", sa.String(1024)),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("idempotency_key", name="uq_investigation_runs_idempotency_key"),
        sa.UniqueConstraint("id", "incident_id", name="uq_investigation_runs_id_incident"),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'completed_limited', "
            "'failed_retryable', 'failed_validation', 'failed')",
            name="ck_investigation_runs_status",
        ),
        sa.CheckConstraint(
            "evidence_completeness IN ('complete', 'partial', 'failed', 'unsupported', 'missing')",
            name="ck_investigation_runs_completeness",
        ),
        sa.CheckConstraint("attempts >= 0", name="ck_investigation_runs_attempts_non_negative"),
        sa.CheckConstraint(
            "validation_attempts >= 0", name="ck_investigation_runs_validation_attempts_non_negative"
        ),
        sa.CheckConstraint("prompt_bytes >= 0", name="ck_investigation_runs_prompt_bytes_non_negative"),
        sa.CheckConstraint("response_bytes >= 0", name="ck_investigation_runs_response_bytes_non_negative"),
        sa.CheckConstraint(
            "latency_ms IS NULL OR latency_ms >= 0", name="ck_investigation_runs_latency_non_negative"
        ),
    )
    op.create_index("ix_investigation_runs_incident_created", "investigation_runs", ["incident_id", "created_at"])
    op.create_index("ix_investigation_runs_status_lease", "investigation_runs", ["status", "lease_expires_at"])

    op.create_table(
        "investigation_reports",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "run_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("investigation_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("incidents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("summary", sa.String(2048), nullable=False),
        sa.Column("overall_confidence", sa.String(24), nullable=False),
        sa.Column("report_json", postgresql.JSONB(), nullable=False),
        sa.Column("report_hash", sa.String(64), nullable=False),
        sa.Column("cited_evidence_ids", postgresql.JSONB(), nullable=False),
        sa.Column("grounding_status", sa.String(24), nullable=False),
        sa.Column("schema_version", sa.String(32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("run_id", name="uq_investigation_reports_run_id"),
        sa.UniqueConstraint("id", "incident_id", name="uq_investigation_reports_id_incident"),
        sa.ForeignKeyConstraint(
            ["run_id", "incident_id"],
            ["investigation_runs.id", "investigation_runs.incident_id"],
            name="fk_investigation_reports_run_incident",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "overall_confidence IN ('high', 'medium', 'low', 'insufficient_evidence')",
            name="ck_investigation_reports_confidence",
        ),
        sa.CheckConstraint(
            "grounding_status IN ('verified', 'verified_limited')",
            name="ck_investigation_reports_grounding",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(report_json) = 'object'",
            name="ck_investigation_reports_json_object",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(cited_evidence_ids) = 'array'",
            name="ck_investigation_reports_cited_array",
        ),
    )
    op.create_index(
        "ix_investigation_reports_incident_created", "investigation_reports", ["incident_id", "created_at"]
    )

    op.create_table(
        "investigation_findings",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "report_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("investigation_reports.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "incident_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("incidents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("statement", sa.String(1024), nullable=False),
        sa.Column("confidence", sa.String(24)),
        sa.Column("evidence_ids", postgresql.JSONB(), nullable=False),
        sa.UniqueConstraint(
            "report_id", "kind", "ordinal", name="uq_investigation_findings_report_kind_ordinal"
        ),
        sa.ForeignKeyConstraint(
            ["report_id", "incident_id"],
            ["investigation_reports.id", "investigation_reports.incident_id"],
            name="fk_investigation_findings_report_incident",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "kind IN ('observed_fact', 'hypothesis', 'contributing_factor', 'diagnostic_step')",
            name="ck_investigation_findings_kind",
        ),
        sa.CheckConstraint("ordinal >= 0", name="ck_investigation_findings_ordinal_non_negative"),
        sa.CheckConstraint(
            "confidence IS NULL OR confidence IN ('high', 'medium', 'low', 'insufficient_evidence')",
            name="ck_investigation_findings_confidence",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(evidence_ids) = 'array' "
            "AND (kind <> 'observed_fact' OR jsonb_array_length(evidence_ids) > 0)",
            name="ck_investigation_findings_evidence_ids",
        ),
    )
    op.create_index(
        "ix_investigation_findings_report_kind", "investigation_findings", ["report_id", "kind", "ordinal"]
    )
    op.create_index("ix_investigation_findings_incident", "investigation_findings", ["incident_id"])


def downgrade() -> None:
    op.drop_index("ix_investigation_findings_incident", table_name="investigation_findings")
    op.drop_index("ix_investigation_findings_report_kind", table_name="investigation_findings")
    op.drop_table("investigation_findings")
    op.drop_index("ix_investigation_reports_incident_created", table_name="investigation_reports")
    op.drop_table("investigation_reports")
    op.drop_index("ix_investigation_runs_status_lease", table_name="investigation_runs")
    op.drop_index("ix_investigation_runs_incident_created", table_name="investigation_runs")
    op.drop_table("investigation_runs")
