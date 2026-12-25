"""Add explicit dispatcher leases and isolated durable local queue."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0003_local_queue_leases"
down_revision = "0002_outbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("outbox_messages", sa.Column("lease_owner", sa.String(128)))
    op.add_column("outbox_messages", sa.Column("lease_expires_at", sa.DateTime(timezone=True)))
    op.add_column("outbox_messages", sa.Column("next_attempt_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False))
    op.create_table(
        "local_queue_messages",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("outbox_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("outbox_messages.id", ondelete="CASCADE"), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("state", sa.String(16), server_default="pending", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("lease_owner", sa.String(128)), sa.Column("lease_token", sa.String(36)),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)), sa.Column("last_error", sa.String(1024)),
        sa.UniqueConstraint("outbox_id", name="uq_local_queue_outbox_id"),
    )
    op.create_index("ix_local_queue_state_visible", "local_queue_messages", ["state", "available_at", "lease_expires_at"])


def downgrade() -> None:
    op.drop_index("ix_local_queue_state_visible", table_name="local_queue_messages")
    op.drop_table("local_queue_messages")
    op.drop_column("outbox_messages", "next_attempt_at")
    op.drop_column("outbox_messages", "lease_expires_at")
    op.drop_column("outbox_messages", "lease_owner")
