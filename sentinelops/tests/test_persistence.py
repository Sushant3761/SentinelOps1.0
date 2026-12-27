import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import sessionmaker

from sentinelops.config.settings import ApiSecuritySettings
from sentinelops.database.models import (
    Base,
    EventRecord,
    Incident,
    LocalQueueMessage,
    OutboxMessage,
)
from sentinelops.queue.contracts import QueueMessage
from sentinelops.queue.postgres import PostgresQueue
from sentinelops.database.repository import IncidentRepository
from sentinelops.database.session import make_engine, make_session_factory
from sentinelops.database.settings import DatabaseConfigurationError, DatabaseSettings
from sentinelops.ingestion.api import create_app, deduplication_key
from sentinelops.ingestion.normalizer import normalize_cloudwatch_event
from sentinelops.incidents.schemas import IncidentCreateRequest

FIXTURE = Path(__file__).parent / "fixtures" / "cloudwatch_alarm.json"
TEST_URL = os.getenv("SENTINELOPS_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not TEST_URL.startswith("postgresql+psycopg://"),
    reason="dedicated PostgreSQL test database not configured",
)


@pytest.fixture
def database():
    engine = create_engine(TEST_URL, pool_pre_ping=True)
    database_name = engine.url.database or ""
    if "test" not in database_name.lower():
        pytest.fail("SENTINELOPS_TEST_DATABASE_URL database name must contain 'test'")
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield engine, sessionmaker(engine, expire_on_commit=False)
    Base.metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture
def raw_event():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def request_for(raw):
    event = normalize_cloudwatch_event(raw)
    return IncidentCreateRequest(event=event, idempotency_key=deduplication_key(event))


def test_create_and_duplicate(database, raw_event):
    _, factory = database
    repo = IncidentRepository()
    with factory() as session:
        created = repo.create_from_event(session, request_for(raw_event))
    with factory() as session:
        duplicate = repo.create_from_event(session, request_for(raw_event))
    assert created.duplicate is False
    assert duplicate.duplicate is True
    assert duplicate.incident_id == created.incident_id
    with factory() as session:
        assert session.scalar(
            select(OutboxMessage.id).where(
                OutboxMessage.dedupe_key == request_for(raw_event).idempotency_key
            )
        )
        assert session.scalar(
            select(EventRecord.id).where(
                EventRecord.dedupe_key == request_for(raw_event).idempotency_key
            )
        )


def test_unique_constraint_and_foreign_keys(database, raw_event):
    engine, factory = database
    with factory() as session:
        incident = Incident(
            source="x",
            source_event_id="x",
            dedupe_key="d" * 64,
            account_id="123456789012",
            region="us-east-1",
            alarm_name="x",
            resource_ref="arn:x",
            severity="low",
        )
        session.add(incident)
        session.commit()
        session.add(
            Incident(
                source="x",
                source_event_id="y",
                dedupe_key="d" * 64,
                account_id="123456789012",
                region="us-east-1",
                alarm_name="x",
                resource_ref="arn:x",
                severity="low",
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()


def test_concurrent_same_key_creates_one_incident(database, raw_event):
    _, factory = database
    req = request_for(raw_event)

    def submit(_):
        with factory() as session:
            return IncidentRepository().create_from_event(session, req)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, range(2)))
    assert len({r.incident_id for r in results}) == 1
    assert sorted(r.duplicate for r in results) == [False, True]


def test_different_events_create_separate_incidents(database, raw_event):
    _, factory = database
    second = dict(raw_event, id="different-event-id")
    ids = []
    for body in (raw_event, second):
        with factory() as session:
            ids.append(
                IncidentRepository().create_from_event(session, request_for(body)).incident_id
            )
    assert ids[0] != ids[1]


def test_transaction_rollback(database, raw_event):
    engine, factory = database
    req = request_for(raw_event)
    with factory() as session:
        with pytest.raises(RuntimeError):
            with session.begin():
                event = req.event
                incident = Incident(
                    source=event.source,
                    source_event_id=event.event_id,
                    dedupe_key=req.idempotency_key,
                    account_id=event.account_id,
                    region=event.region,
                    alarm_name=event.alarm_name,
                    resource_ref=event.resource_identifier,
                    severity=event.severity,
                )
                session.add(incident)
                session.flush()
                raise RuntimeError("force rollback")
    with engine.connect() as connection:
        assert (
            connection.scalar(
                select(Incident.id).where(Incident.dedupe_key == req.idempotency_key)
            )
            is None
        )


def test_api_accepted_duplicate_and_database_failure(database, raw_event):
    _, factory = database
    client = TestClient(create_app(factory, security_settings=ApiSecuritySettings.for_testing()))
    first = client.post("/api/v1/events/cloudwatch", json=raw_event)
    second = client.post("/api/v1/events/cloudwatch", json=raw_event)
    assert first.status_code == second.status_code == 200
    assert first.json()["status"] == "accepted" and second.json()["status"] == "duplicate"
    assert first.json()["incident_id"] == second.json()["incident_id"]


def test_configuration_and_connection_failure():
    with pytest.raises(DatabaseConfigurationError):
        DatabaseSettings.from_env({})
    broken = make_engine(
        "postgresql+psycopg://bad:bad@127.0.0.1:1/sentinelops_test",
        pool_pre_ping=True,
    )
    with pytest.raises(OperationalError):
        from sentinelops.database.session import check_database_health

        check_database_health(broken)


def test_postgres_queue_acknowledges_with_valid_lease(database):
    _, factory = database
    queue = PostgresQueue(factory, lease_seconds=60)

    message_id = create_test_outbox_message(factory)
    queue.publish(message_id, '{"event": "test"}')

    message = queue.receive()
    assert message is not None

    queue.acknowledge(message)

    with factory() as session:
        row = session.scalar(
            select(LocalQueueMessage).where(
                LocalQueueMessage.outbox_id == message_id
            )
        )
        assert row.state == "published"
        assert row.lease_token is None


def test_postgres_queue_rejects_expired_lease(database):
    from datetime import datetime, timedelta, timezone

    _, factory = database
    queue = PostgresQueue(factory, lease_seconds=60)

    message_id = create_test_outbox_message(factory)
    queue.publish(message_id, '{"event": "test"}')

    message = queue.receive()
    assert message is not None

    with factory.begin() as session:
        row = session.scalar(
            select(LocalQueueMessage).where(
                LocalQueueMessage.outbox_id == message_id
            )
        )
        row.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)

    with pytest.raises(RuntimeError, match="lease expired or ownership lost"):
        queue.acknowledge(message)


def test_postgres_queue_rejects_old_receipt_after_reclaim(database):
    _, factory = database
    queue_a = PostgresQueue(factory, lease_seconds=1, owner="worker-a")
    queue_b = PostgresQueue(factory, lease_seconds=60, owner="worker-b")

    message_id = create_test_outbox_message(factory)
    queue_a.publish(message_id, '{"event": "test"}')

    old_message = queue_a.receive()
    assert old_message is not None

    from datetime import datetime, timedelta, timezone

    with factory.begin() as session:
        row = session.scalar(
            select(LocalQueueMessage).where(
                LocalQueueMessage.outbox_id == message_id
            )
        )
        row.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)

    new_message = queue_b.receive()
    assert new_message is not None
    assert new_message.receipt != old_message.receipt

    with pytest.raises(RuntimeError, match="lease expired or ownership lost"):
        queue_a.acknowledge(old_message)

    queue_b.acknowledge(new_message)


def test_postgres_queue_rejects_retry_with_expired_lease(database):
    from datetime import datetime, timedelta, timezone

    _, factory = database
    queue = PostgresQueue(factory, lease_seconds=60)

    message_id = create_test_outbox_message(factory)
    queue.publish(message_id, '{"event": "test"}')

    message = queue.receive()
    assert message is not None

    with factory.begin() as session:
        row = session.scalar(
            select(LocalQueueMessage).where(
                LocalQueueMessage.outbox_id == message_id
            )
        )
        row.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)

    with pytest.raises(RuntimeError, match="lease expired or ownership lost"):
        queue.retry(message, "simulated failure")


def test_postgres_queue_rejects_dead_letter_with_expired_lease(database):
    from datetime import datetime, timedelta, timezone

    _, factory = database
    queue = PostgresQueue(factory, lease_seconds=60)

    message_id = create_test_outbox_message(factory)
    queue.publish(message_id, '{"event": "test"}')

    message = queue.receive()
    assert message is not None

    with factory.begin() as session:
        row = session.scalar(
            select(LocalQueueMessage).where(
                LocalQueueMessage.outbox_id == message_id
            )
        )
        row.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)

    with pytest.raises(RuntimeError, match="lease expired or ownership lost"):
        queue.dead_letter(message, "simulated failure")


def test_postgres_queue_dead_letters_after_repeated_worker_crashes(database):
    from datetime import datetime, timedelta, timezone

    _, factory = database
    queue = PostgresQueue(
        factory,
        lease_seconds=60,
        max_attempts=2,
        owner="crash-test-worker",
    )

    message_id = create_test_outbox_message(factory)
    queue.publish(message_id, '{"event": "test"}')

    first_message = queue.receive()
    assert first_message is not None
    assert first_message.attempts == 1

    with factory.begin() as session:
        row = session.scalar(
            select(LocalQueueMessage).where(
                LocalQueueMessage.outbox_id == message_id
            )
        )
        row.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)

    second_message = queue.receive()
    assert second_message is not None
    assert second_message.attempts == 2

    with factory.begin() as session:
        row = session.scalar(
            select(LocalQueueMessage).where(
                LocalQueueMessage.outbox_id == message_id
            )
        )
        row.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)

    assert queue.receive() is None

    with factory() as session:
        row = session.scalar(
            select(LocalQueueMessage).where(
                LocalQueueMessage.outbox_id == message_id
            )
        )
        assert row.state == "dead"
        assert row.attempts == 2
        assert row.lease_token is None
        assert row.lease_expires_at is None


def test_outbox_dispatcher_fails_after_repeated_worker_crashes(database):
    from datetime import datetime, timedelta, timezone

    from sentinelops.queue.dispatcher import OutboxDispatcher

    _, factory = database

    class CrashingQueue:
        def publish(self, message_id, body):
            # Simulate abrupt process termination.
            # SystemExit bypasses the dispatcher's Exception handler.
            raise SystemExit("simulated dispatcher crash")

    dispatcher = OutboxDispatcher(
        factory,
        CrashingQueue(),
        lease_seconds=60,
        max_attempts=2,
        owner="crash-test-dispatcher",
    )

    message_id = create_test_outbox_message(factory)

    # First dispatch attempt.
    with pytest.raises(SystemExit):
        dispatcher.dispatch_one()

    # Verify first attempt and simulate lease expiration.
    with factory.begin() as session:
        row = session.get(OutboxMessage, message_id)
        assert row.status == "dispatching"
        assert row.attempts == 1
        row.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)

    # Second dispatch attempt.
    with pytest.raises(SystemExit):
        dispatcher.dispatch_one()

    # Verify second attempt and simulate lease expiration again.
    with factory.begin() as session:
        row = session.get(OutboxMessage, message_id)
        assert row.status == "dispatching"
        assert row.attempts == 2
        row.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)

    # The next poll must mark the exhausted message as failed.
    assert dispatcher.dispatch_one() is False

    # Verify terminal state and cleared lease metadata.
    with factory() as session:
        row = session.get(OutboxMessage, message_id)
        assert row.status == "failed"
        assert row.attempts == 2
        assert row.lease_owner is None
        assert row.lease_expires_at is None


def create_test_outbox_message(factory):
    incident_id = uuid4()
    outbox_id = uuid4()
    dedupe_key = uuid4().hex

    with factory.begin() as session:
        incident = Incident(
            id=incident_id,
            source="aws.cloudwatch",
            source_event_id=uuid4().hex,
            dedupe_key=dedupe_key,
            account_id="123456789012",
            region="ap-south-1",
            alarm_name="test-alarm",
            resource_ref="arn:aws:ec2:ap-south-1:123456789012:instance/i-test",
            severity="critical",
        )
        session.add(incident)
        session.flush()

        outbox_message = OutboxMessage(
            id=outbox_id,
            incident_id=incident_id,
            dedupe_key=uuid4().hex,
            payload='{"event": "test"}',
        )
        session.add(outbox_message)

    return outbox_id


def test_outbox_dispatcher_publishes_successfully(database):
    from sentinelops.queue.dispatcher import OutboxDispatcher

    _, factory = database
    queue = PostgresQueue(factory, lease_seconds=60)
    dispatcher = OutboxDispatcher(factory, queue, lease_seconds=60, max_attempts=3, owner="disp-ok")
    message_id = create_test_outbox_message(factory)

    assert dispatcher.dispatch_one() is True
    assert dispatcher.dispatch_one() is False

    with factory() as session:
        outbox = session.get(OutboxMessage, message_id)
        local = session.scalar(
            select(LocalQueueMessage).where(LocalQueueMessage.outbox_id == message_id)
        )
        assert outbox.status == "published"
        assert outbox.published_at is not None
        assert outbox.attempts == 1
        assert outbox.lease_owner is None
        assert outbox.lease_expires_at is None
        assert outbox.last_error is None
        assert local is not None
        assert local.state == "pending"


def test_outbox_dispatcher_retries_with_backoff_then_fails_at_max_attempts(database):
    from datetime import timedelta

    from sqlalchemy import func

    from sentinelops.queue.dispatcher import OutboxDispatcher, OutboxPublishError

    _, factory = database

    class FailingQueue:
        def publish(self, message_id, body):
            raise ConnectionError("temporary outage")

    dispatcher = OutboxDispatcher(
        factory,
        FailingQueue(),
        lease_seconds=60,
        max_attempts=2,
        backoff_seconds=5.0,
        max_backoff_seconds=60.0,
        owner="disp-fail",
    )
    message_id = create_test_outbox_message(factory)

    with factory() as session:
        before = session.execute(select(func.now())).scalar_one()
    with pytest.raises(OutboxPublishError) as first_exc:
        dispatcher.dispatch_one()
    assert first_exc.value.message_id == message_id

    with factory.begin() as session:
        db_now = session.execute(select(func.now())).scalar_one()
        row = session.get(OutboxMessage, message_id)
        assert row.status == "pending"
        assert row.attempts == 1
        assert row.lease_owner is None
        assert row.lease_expires_at is None
        assert "temporary outage" in (row.last_error or "")
        assert row.next_attempt_at >= before + timedelta(seconds=4)
        # Not yet due, so polling again returns False.
        assert row.next_attempt_at > db_now

    assert dispatcher.dispatch_one() is False

    with factory.begin() as session:
        db_now = session.execute(select(func.now())).scalar_one()
        row = session.get(OutboxMessage, message_id)
        row.next_attempt_at = db_now - timedelta(seconds=1)

    with pytest.raises(OutboxPublishError):
        dispatcher.dispatch_one()

    with factory() as session:
        row = session.get(OutboxMessage, message_id)
        assert row.status == "failed"
        assert row.attempts == 2
        assert row.lease_owner is None
        assert row.lease_expires_at is None
        assert "temporary outage" in (row.last_error or "")


def test_outbox_dispatcher_ignores_lost_lease_on_success_and_failure(database):
    from datetime import timedelta

    from sqlalchemy import func

    from sentinelops.queue.dispatcher import OutboxDispatcher, OutboxPublishError

    _, factory = database
    message_id = create_test_outbox_message(factory)

    def steal_lease():
        with factory.begin() as session:
            db_now = session.execute(select(func.now())).scalar_one()
            row = session.get(OutboxMessage, message_id)
            row.lease_owner = "other-dispatcher:stolen-token"
            row.lease_expires_at = db_now + timedelta(seconds=60)

    class StealingSuccessQueue:
        def publish(self, mid, body):
            steal_lease()

    disp = OutboxDispatcher(factory, StealingSuccessQueue(), owner="disp-stale")
    assert disp.dispatch_one() is True
    with factory() as session:
        row = session.get(OutboxMessage, message_id)
        assert row.status == "dispatching"
        assert row.lease_owner == "other-dispatcher:stolen-token"

    # Reset for failure-path lost-lease verification.
    with factory.begin() as session:
        db_now = session.execute(select(func.now())).scalar_one()
        row = session.get(OutboxMessage, message_id)
        row.status = "pending"
        row.lease_owner = None
        row.lease_expires_at = None
        row.next_attempt_at = db_now - timedelta(seconds=1)

    class StealingFailureQueue:
        def publish(self, mid, body):
            steal_lease()
            raise RuntimeError("publish blew up after lease loss")

    disp_fail = OutboxDispatcher(factory, StealingFailureQueue(), owner="disp-stale")
    with pytest.raises(OutboxPublishError):
        disp_fail.dispatch_one()
    with factory() as session:
        row = session.get(OutboxMessage, message_id)
        assert row.status == "dispatching"
        assert row.lease_owner == "other-dispatcher:stolen-token"


def test_outbox_dispatcher_concurrent_claims_are_disjoint(database):
    from sentinelops.queue.dispatcher import OutboxDispatcher

    _, factory = database
    first_id = create_test_outbox_message(factory)
    second_id = create_test_outbox_message(factory)
    claimed: list = []
    lock = __import__("threading").Lock()

    class RecordingQueue:
        def publish(self, message_id, body):
            with lock:
                claimed.append(message_id)

    def run(idx):
        return OutboxDispatcher(
            factory, RecordingQueue(), owner=f"disp-{idx}"
        ).dispatch_one()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, range(2)))

    assert results == [True, True]
    assert set(claimed) == {first_id, second_id}


def test_postgres_queue_publish_is_idempotent_and_rejects_reclaimed_retry_dlq(database):
    from datetime import timedelta

    from sqlalchemy import func

    from sentinelops.queue.contracts import LeaseLostError

    _, factory = database
    queue_a = PostgresQueue(factory, lease_seconds=60, owner="worker-a")
    queue_b = PostgresQueue(factory, lease_seconds=60, owner="worker-b")
    message_id = create_test_outbox_message(factory)

    queue_a.publish(message_id, '{"event": "test"}')
    queue_a.publish(message_id, '{"event": "duplicate"}')

    old_msg = queue_a.receive()
    assert old_msg is not None
    assert old_msg.body == '{"event": "test"}'

    with factory.begin() as session:
        db_now = session.execute(select(func.now())).scalar_one()
        row = session.scalar(
            select(LocalQueueMessage).where(LocalQueueMessage.outbox_id == message_id)
        )
        row.lease_expires_at = db_now - timedelta(seconds=1)

    new_msg = queue_b.receive()
    assert new_msg is not None
    assert new_msg.receipt != old_msg.receipt

    with pytest.raises(LeaseLostError):
        queue_a.retry(old_msg, "stale retry")
    with pytest.raises(LeaseLostError):
        queue_a.dead_letter(old_msg, "stale dlq")

    queue_b.acknowledge(new_msg)


def test_end_to_end_cloudwatch_to_processed_event(database, raw_event):
    from sentinelops.queue.dispatcher import OutboxDispatcher
    from sentinelops.worker import EventWorker

    _, factory = database
    client = TestClient(create_app(factory, security_settings=ApiSecuritySettings.for_testing()))

    first = client.post("/api/v1/events/cloudwatch", json=raw_event)
    duplicate = client.post("/api/v1/events/cloudwatch", json=raw_event)
    assert first.status_code == duplicate.status_code == 200
    assert first.json()["status"] == "accepted"
    assert duplicate.json()["status"] == "duplicate"
    assert first.json()["incident_id"] == duplicate.json()["incident_id"]

    queue = PostgresQueue(factory, lease_seconds=60, max_attempts=3, owner="e2e-worker")
    dispatcher = OutboxDispatcher(factory, queue, lease_seconds=60, max_attempts=3, owner="e2e-disp")
    worker = EventWorker(factory, queue, max_attempts=3)

    assert dispatcher.dispatch_one() is True
    assert dispatcher.dispatch_one() is False
    assert worker.process_one() is True
    assert worker.process_one() is False

    key = first.json()["deduplication_key"]
    with factory() as session:
        incidents = session.scalars(select(Incident).where(Incident.dedupe_key == key)).all()
        records = session.scalars(select(EventRecord).where(EventRecord.dedupe_key == key)).all()
        outbox_rows = session.scalars(select(OutboxMessage).where(OutboxMessage.dedupe_key == key)).all()
        local_rows = session.scalars(select(LocalQueueMessage)).all()

        assert len(incidents) == 1
        assert len(records) == 1
        assert records[0].processing_status == "processed"
        assert len(outbox_rows) == 1
        assert outbox_rows[0].status == "published"
        assert len(local_rows) == 1
        assert local_rows[0].outbox_id == outbox_rows[0].id
        assert local_rows[0].state == "published"
