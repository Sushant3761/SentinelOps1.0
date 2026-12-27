"""Idempotent worker for normalized operational events."""

import json
import logging
import os
import signal
import threading

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from sentinelops.database.models import EventRecord
from sentinelops.ingestion.schemas import NormalizedOperationalEvent
from sentinelops.evidence.contracts import PermanentCollectionError, RetryableCollectionError
from sentinelops.investigation.contracts import RetryableProviderError
from sentinelops.queue.contracts import LeaseLostError, MessageQueue

logger = logging.getLogger("sentinelops.worker")


class EventWorker:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        queue: MessageQueue,
        *,
        max_attempts: int = 5,
        evidence_service=None,
        investigation_service=None,
    ) -> None:
        self.sessions, self.queue, self.max_attempts = sessions, queue, max_attempts
        self.evidence_service = evidence_service
        self.investigation_service = investigation_service
        self.stop_event = threading.Event()

    def process_one(self, wait_seconds: int = 1) -> bool:
        message = self.queue.receive(wait_seconds)
        if message is None:
            return False
        try:
            envelope = json.loads(message.body)
            event = NormalizedOperationalEvent.model_validate(envelope["event"])
            dedupe_key = envelope["deduplication_key"]
            if self.evidence_service is None:
                with self.sessions.begin() as session:
                    record = session.scalar(
                        select(EventRecord)
                        .where(EventRecord.dedupe_key == dedupe_key)
                        .with_for_update()
                    )
                    if record is None:
                        raise ValueError("event record does not exist")
                    if record.processing_status != "processed":
                        record.processing_status = "processed"
            else:
                outcome = self.evidence_service.collect_for_event(
                    dedupe_key=dedupe_key,
                    event_id=event.event_id,
                    correlation_id=str(message.message_id),
                    can_retry=message.attempts < self.max_attempts,
                )
                if outcome.should_retry:
                    raise RetryableCollectionError(
                        "EVIDENCE_RETRY",
                        outcome.error_summary or f"Evidence collection {outcome.run_status}",
                    )
            if self.investigation_service is not None:
                inv_outcome = self.investigation_service.investigate_for_event(dedupe_key=dedupe_key)
                if inv_outcome.should_retry:
                    raise RetryableProviderError(
                        "INVESTIGATION_RETRY",
                        inv_outcome.error_summary or f"Investigation {inv_outcome.run_status}",
                    )
        except (ValidationError, ValueError, KeyError, json.JSONDecodeError, PermanentCollectionError) as exc:
            logger.exception(
                "permanent event failure",
                extra={"message_id": str(message.message_id), "attempt": message.attempts},
            )
            try:
                self.queue.dead_letter(message, str(exc))
            except LeaseLostError:
                logger.warning(
                    "lease lost during dead-letter",
                    extra={"message_id": str(message.message_id), "attempt": message.attempts},
                )
            return True
        except Exception as exc:
            logger.exception(
                "recoverable event failure",
                extra={"message_id": str(message.message_id), "attempt": message.attempts},
            )
            try:
                if message.attempts >= self.max_attempts:
                    self.queue.dead_letter(message, str(exc))
                else:
                    self.queue.retry(message, str(exc))
            except LeaseLostError:
                logger.warning(
                    "lease lost during retry or dead-letter",
                    extra={"message_id": str(message.message_id), "attempt": message.attempts},
                )
            return True

        try:
            self.queue.acknowledge(message)
        except LeaseLostError:
            logger.warning(
                "lease lost during acknowledgement",
                extra={"message_id": str(message.message_id), "attempt": message.attempts},
            )
            return True
        logger.info("event processed", extra={"event_id": event.event_id, "attempt": message.attempts})
        return True

    def run(self, poll_seconds: int = 10) -> None:
        while not self.stop_event.is_set():
            processed = False
            for index in range(getattr(self, "batch_size", 1)):
                if self.stop_event.is_set():
                    break
                if not self.process_one(wait_seconds=poll_seconds if index == 0 else 0):
                    break
                processed = True
            if not processed:
                self.stop_event.wait(poll_seconds)

    def stop(self) -> None:
        self.stop_event.set()


def install_shutdown_handlers(worker: EventWorker) -> None:
    signal.signal(signal.SIGINT, lambda *_: worker.stop())
    signal.signal(signal.SIGTERM, lambda *_: worker.stop())


def main() -> int:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    from sentinelops.database.session import make_engine_from_settings, make_session_factory
    from sentinelops.database.settings import DatabaseSettings
    from sentinelops.queue.postgres import PostgresQueue
    from sentinelops.queue.settings import QueueSettings
    from sentinelops.queue.sqs import SQSQueue

    config = QueueSettings.from_env()
    engine = make_engine_from_settings(DatabaseSettings.from_env())
    sessions = make_session_factory(engine)
    if config.backend == "postgres":
        queue = PostgresQueue(sessions, lease_seconds=config.lease_seconds, max_attempts=config.max_attempts,
                              backoff_seconds=config.backoff_seconds, max_backoff_seconds=config.max_backoff_seconds,
                              owner=f"worker-{os.getpid()}")
    else:
        queue = SQSQueue(config.queue_url or "", dlq_url=config.dlq_url or "", region=config.region,
                         visibility_timeout=config.visibility_seconds)
    evidence_service = None
    from sentinelops.evidence.settings import EvidenceSettings

    evidence_config = EvidenceSettings.from_env()
    if evidence_config.backend == "aws":
        from sentinelops.evidence.collectors.cloudwatch_alarm import build_default_cloudwatch_collectors
        from sentinelops.evidence.registry import CollectorRegistry
        from sentinelops.evidence.service import EvidenceCollectionService

        if config.lease_seconds < evidence_config.total_timeout_seconds + 15:
            logger.warning(
                "queue lease_seconds should exceed evidence total_timeout_seconds + 15s",
                extra={
                    "lease_seconds": config.lease_seconds,
                    "evidence_total_timeout_seconds": evidence_config.total_timeout_seconds,
                },
            )
        registry = CollectorRegistry(enabled_collector_ids=evidence_config.enabled_collectors)
        for collector in build_default_cloudwatch_collectors(
            region=evidence_config.region,
            allowed_accounts=evidence_config.allowed_account_ids,
            allowed_regions=evidence_config.allowed_regions,
        ):
            registry.register(collector)
        evidence_service = EvidenceCollectionService(sessions, registry, evidence_config)

    investigation_service = None
    from sentinelops.investigation.settings import InvestigationSettings

    investigation_config = InvestigationSettings.from_env()
    if investigation_config.backend == "fake":
        from sentinelops.investigation.gateway import DeterministicFakeGateway
        from sentinelops.investigation.service import InvestigationService

        expected_timeout = (
            (evidence_config.total_timeout_seconds if evidence_service is not None else 0)
            + investigation_config.timeout_seconds
            + 15
        )
        if config.lease_seconds < expected_timeout:
            logger.warning(
                "queue lease_seconds should exceed evidence + investigation timeouts + 15s",
                extra={
                    "lease_seconds": config.lease_seconds,
                    "expected_min_lease_seconds": expected_timeout,
                },
            )
        gateway = DeterministicFakeGateway(model_id=investigation_config.model_id)
        investigation_service = InvestigationService(sessions, gateway, investigation_config)

    worker = EventWorker(
        sessions,
        queue,
        max_attempts=config.max_attempts,
        evidence_service=evidence_service,
        investigation_service=investigation_service,
    )
    worker.batch_size = config.batch_size
    install_shutdown_handlers(worker)
    try:
        worker.run(config.poll_seconds)
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
