"""Continuously dispatch committed outbox rows to selected backend."""

import logging
import os
import signal
import threading

from sentinelops.database.session import make_engine_from_settings, make_session_factory
from sentinelops.database.settings import DatabaseSettings
from sentinelops.queue.dispatcher import OutboxDispatcher, OutboxPublishError
from sentinelops.queue.postgres import PostgresQueue
from sentinelops.queue.settings import QueueSettings
from sentinelops.queue.sqs import SQSQueue

logger = logging.getLogger("sentinelops.outbox")


def run_dispatcher_loop(
    dispatcher: OutboxDispatcher,
    poll_seconds: int,
    stop_event: threading.Event,
) -> None:
    """Poll the outbox until stopped; survive transient publish failures."""
    while not stop_event.is_set():
        try:
            dispatched = dispatcher.dispatch_one()
        except OutboxPublishError as exc:
            logger.warning(
                "continuing dispatcher loop after publish failure",
                extra={"message_id": str(exc.message_id)},
            )
            stop_event.wait(poll_seconds)
            continue
        if not dispatched:
            stop_event.wait(poll_seconds)


def main() -> int:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    config = QueueSettings.from_env()
    engine = make_engine_from_settings(DatabaseSettings.from_env())
    sessions = make_session_factory(engine)
    if config.backend == "postgres":
        target = PostgresQueue(
            sessions,
            lease_seconds=config.lease_seconds,
            max_attempts=config.max_attempts,
            backoff_seconds=config.backoff_seconds,
            max_backoff_seconds=config.max_backoff_seconds,
        )
    else:
        target = SQSQueue(
            config.queue_url or "",
            dlq_url=config.dlq_url or "",
            region=config.region,
            visibility_timeout=config.visibility_seconds,
        )
    dispatcher = OutboxDispatcher(
        sessions,
        target,
        lease_seconds=config.lease_seconds,
        max_attempts=config.max_attempts,
        backoff_seconds=config.backoff_seconds,
        max_backoff_seconds=config.max_backoff_seconds,
        owner=f"dispatcher-{os.getpid()}",
    )
    stop_event = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop_event.set())
    signal.signal(signal.SIGTERM, lambda *_: stop_event.set())
    try:
        run_dispatcher_loop(dispatcher, config.poll_seconds, stop_event)
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
