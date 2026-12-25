"""Publish committed outbox events to an external queue with retry-safe state."""

import logging
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session, sessionmaker

from sentinelops.database.models import OutboxMessage
from sentinelops.queue.contracts import MessageQueue

logger = logging.getLogger("sentinelops.outbox")


class OutboxPublishError(RuntimeError):
    """Raised when publishing a claimed outbox message fails after retry state is recorded."""

    def __init__(self, message_id, cause: Exception) -> None:
        super().__init__(f"Outbox publish failed for message {message_id}: {cause}")
        self.message_id = message_id


class OutboxDispatcher:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        queue: MessageQueue,
        *,
        lease_seconds: int = 60,
        max_attempts: int = 8,
        backoff_seconds: float = 1.0,
        max_backoff_seconds: float = 300.0,
        owner: str = "dispatcher",
    ) -> None:
        if (
            lease_seconds < 1
            or max_attempts < 1
            or backoff_seconds <= 0
            or max_backoff_seconds < backoff_seconds
            or not owner
            or len(owner) > 91
        ):
            raise ValueError("invalid dispatcher retry or lease configuration")

        self.sessions = sessions
        self.queue = queue
        self.lease_seconds = lease_seconds
        self.max_attempts = max_attempts
        self.owner = owner
        self.backoff_seconds = backoff_seconds
        self.max_backoff_seconds = max_backoff_seconds

    def dispatch_one(self) -> bool:
        with self.sessions.begin() as session:
            # Use PostgreSQL's clock so host/container clock skew cannot hide due rows
            # or distort lease expiration checks.
            now = session.execute(select(func.now())).scalar_one()

            # Mark exhausted messages as failed, including messages
            # abandoned by dispatchers that crashed.
            exhausted_ids = (
                select(OutboxMessage.id)
                .where(
                    OutboxMessage.status.in_(("pending", "dispatching")),
                    OutboxMessage.attempts >= self.max_attempts,
                    OutboxMessage.next_attempt_at <= now,
                    or_(
                        OutboxMessage.lease_expires_at.is_(None),
                        OutboxMessage.lease_expires_at <= now,
                    ),
                )
                .with_for_update(skip_locked=True)
            )
            exhausted = session.execute(
                update(OutboxMessage)
                .where(OutboxMessage.id.in_(exhausted_ids))
                .values(
                    status="failed",
                    lease_owner=None,
                    lease_expires_at=None,
                    last_error=func.coalesce(
                        OutboxMessage.last_error,
                        "Maximum dispatch attempts exceeded",
                    ),
                )
            )
            if exhausted.rowcount:
                logger.warning(
                    "outbox messages marked failed after exhausting attempts",
                    extra={"count": exhausted.rowcount},
                )

            row = session.scalar(
                select(OutboxMessage)
                .where(
                    OutboxMessage.status.in_(("pending", "dispatching")),
                    OutboxMessage.attempts < self.max_attempts,
                    OutboxMessage.next_attempt_at <= now,
                    or_(
                        OutboxMessage.lease_expires_at.is_(None),
                        OutboxMessage.lease_expires_at <= now,
                    ),
                )
                .order_by(OutboxMessage.created_at)
                .with_for_update(skip_locked=True)
                .limit(1)
            )

            if row is None:
                return False

            row.status = "dispatching"
            row.attempts += 1

            lease_token = str(uuid4())
            row.lease_owner = f"{self.owner}:{lease_token}"
            row.lease_expires_at = now + timedelta(seconds=self.lease_seconds)

            message_id = row.id
            payload = row.payload
            attempt = row.attempts
            lease_owner = row.lease_owner

        try:
            self.queue.publish(message_id, payload)

        except Exception as exc:
            logger.exception(
                "outbox publish failed",
                extra={"message_id": str(message_id), "attempt": attempt},
            )

            with self.sessions.begin() as session:
                now = session.execute(select(func.now())).scalar_one()

                row = session.scalar(
                    select(OutboxMessage)
                    .where(
                        OutboxMessage.id == message_id,
                        OutboxMessage.status == "dispatching",
                        OutboxMessage.lease_owner == lease_owner,
                        OutboxMessage.lease_expires_at > now,
                    )
                    .with_for_update()
                )

                if row:
                    if row.attempts >= self.max_attempts:
                        row.status = "failed"
                        logger.warning(
                            "outbox message reached max attempts",
                            extra={"message_id": str(message_id), "attempt": row.attempts},
                        )
                    else:
                        delay = min(
                            self.backoff_seconds * (2 ** (row.attempts - 1)),
                            self.max_backoff_seconds,
                        )
                        row.status = "pending"
                        row.next_attempt_at = now + timedelta(seconds=delay)

                    row.lease_owner = None
                    row.lease_expires_at = None
                    row.last_error = str(exc)[:1024]
                else:
                    logger.warning(
                        "outbox lease lost before failure update",
                        extra={"message_id": str(message_id), "attempt": attempt},
                    )

            raise OutboxPublishError(message_id, exc) from exc

        with self.sessions.begin() as session:
            now = session.execute(select(func.now())).scalar_one()

            row = session.scalar(
                select(OutboxMessage)
                .where(
                    OutboxMessage.id == message_id,
                    OutboxMessage.status == "dispatching",
                    OutboxMessage.lease_owner == lease_owner,
                    OutboxMessage.lease_expires_at > now,
                )
                .with_for_update()
            )

            if row:
                row.status = "published"
                row.published_at = now
                row.lease_owner = None
                row.lease_expires_at = None
                row.last_error = None
            else:
                logger.warning(
                    "outbox lease lost before publish confirmation",
                    extra={"message_id": str(message_id), "attempt": attempt},
                )

        return True
