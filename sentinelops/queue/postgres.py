"""Durable local PostgreSQL queue, separate from the transactional outbox."""

from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session, sessionmaker

from sentinelops.database.models import LocalQueueMessage
from sentinelops.queue.contracts import LeaseLostError, QueueMessage


class PostgresQueue:
    def __init__(self, sessions: sessionmaker[Session], *, lease_seconds: int = 60,
                 max_attempts: int = 5, backoff_seconds: float = 1.0,
                 max_backoff_seconds: float = 300.0, owner: str = "local-worker") -> None:
        if lease_seconds < 1 or max_attempts < 1 or backoff_seconds <= 0 or max_backoff_seconds < backoff_seconds:
            raise ValueError("invalid local queue retry or lease configuration")
        self.sessions = sessions
        self.lease_seconds, self.max_attempts = lease_seconds, max_attempts
        self.backoff_seconds, self.max_backoff_seconds = backoff_seconds, max_backoff_seconds
        self.owner = owner

    def publish(self, message_id: UUID, body: str) -> None:
        """Insert the local queue copy idempotently by its outbox ID."""
        from sqlalchemy.dialects.postgresql import insert
        with self.sessions.begin() as session:
            session.execute(insert(LocalQueueMessage).values(outbox_id=message_id, body=body)
                            .on_conflict_do_nothing(constraint="uq_local_queue_outbox_id"))

    def receive(self, wait_seconds: int = 1) -> QueueMessage | None:
        del wait_seconds

        with self.sessions.begin() as session:
            # Use PostgreSQL's clock so host/container clock skew cannot hide due messages
            # or distort lease expiration checks.
            now = session.execute(select(func.now())).scalar_one()

            # Terminalize messages whose retry limit has been exhausted.
            exhausted_ids = (
                select(LocalQueueMessage.id)
                .where(
                    LocalQueueMessage.state.in_(("pending", "retry", "processing")),
                    LocalQueueMessage.attempts >= self.max_attempts,
                    LocalQueueMessage.available_at <= now,
                    or_(
                        LocalQueueMessage.lease_expires_at.is_(None),
                        LocalQueueMessage.lease_expires_at <= now,
                    ),
                )
                .with_for_update(skip_locked=True)
            )
            session.execute(
                update(LocalQueueMessage)
                .where(LocalQueueMessage.id.in_(exhausted_ids))
                .values(
                    state="dead",
                    lease_owner=None,
                    lease_token=None,
                    lease_expires_at=None,
                    last_error=func.coalesce(
                        LocalQueueMessage.last_error,
                        "Maximum attempts exceeded",
                    ),
                )
            )

            # Claim only messages that have attempts remaining.
            row = session.scalar(
                select(LocalQueueMessage)
                .where(
                    LocalQueueMessage.state.in_(("pending", "retry", "processing")),
                    LocalQueueMessage.attempts < self.max_attempts,
                    LocalQueueMessage.available_at <= now,
                    or_(
                        LocalQueueMessage.lease_expires_at.is_(None),
                        LocalQueueMessage.lease_expires_at <= now,
                    ),
                )
                .order_by(LocalQueueMessage.available_at)
                .with_for_update(skip_locked=True)
                .limit(1)
            )

            if row is None:
                return None

            token = str(uuid4())
            row.state = "processing"
            row.attempts += 1
            row.lease_owner = self.owner
            row.lease_token = token
            row.lease_expires_at = now + timedelta(seconds=self.lease_seconds)

            return QueueMessage(
                row.outbox_id,
                row.body,
                token,
                row.attempts,
            )
    def acknowledge(self, message: QueueMessage) -> None:
        with self.sessions.begin() as session:
            result = session.execute(
                update(LocalQueueMessage)
                .where(
                    LocalQueueMessage.outbox_id == message.message_id,
                    LocalQueueMessage.lease_token == message.receipt,
                    LocalQueueMessage.state == "processing",
                    LocalQueueMessage.lease_expires_at > func.now(),
                )
                .values(
                    state="published",
                    lease_owner=None,
                    lease_token=None,
                    lease_expires_at=None,
                    last_error=None,
                )
            )

            if result.rowcount != 1:
                raise LeaseLostError(
                    "Cannot acknowledge message: lease expired or ownership lost"
                )

    def retry(self, message: QueueMessage, error: str) -> None:
        if message.attempts >= self.max_attempts:
            self.dead_letter(message, error)
            return

        delay = min(
            self.backoff_seconds * (2 ** (message.attempts - 1)),
            self.max_backoff_seconds,
        )

        with self.sessions.begin() as session:
            now = session.execute(select(func.now())).scalar_one()
            result = session.execute(
                update(LocalQueueMessage)
                .where(
                    LocalQueueMessage.outbox_id == message.message_id,
                    LocalQueueMessage.lease_token == message.receipt,
                    LocalQueueMessage.state == "processing",
                    LocalQueueMessage.lease_expires_at > now,
                )
                .values(
                    state="retry",
                    available_at=now + timedelta(seconds=delay),
                    lease_owner=None,
                    lease_token=None,
                    lease_expires_at=None,
                    last_error=error[:1024],
                )
            )

            if result.rowcount != 1:
                raise LeaseLostError(
                    "Cannot retry message: lease expired or ownership lost"
                )

    def dead_letter(self, message: QueueMessage, error: str) -> None:
        with self.sessions.begin() as session:
            result = session.execute(
                update(LocalQueueMessage)
                .where(
                    LocalQueueMessage.outbox_id == message.message_id,
                    LocalQueueMessage.lease_token == message.receipt,
                    LocalQueueMessage.state == "processing",
                    LocalQueueMessage.lease_expires_at > func.now(),
                )
                .values(
                    state="dead",
                    lease_owner=None,
                    lease_token=None,
                    lease_expires_at=None,
                    last_error=error[:1024],
                )
            )

            if result.rowcount != 1:
                raise LeaseLostError(
                    "Cannot dead-letter message: lease expired or ownership lost"
                )
