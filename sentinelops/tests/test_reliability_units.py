import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from sentinelops.config.settings import ApiSecuritySettings
from sentinelops.ingestion.api import create_app
from sentinelops.ingestion.normalizer import normalize_cloudwatch_event
from sentinelops.queue.contracts import LeaseLostError, QueueMessage
from sentinelops.queue.dispatcher import OutboxDispatcher, OutboxPublishError
from sentinelops.queue.dispatcher_cli import run_dispatcher_loop
from sentinelops.worker import EventWorker

FIXTURE = Path(__file__).parent / "fixtures" / "cloudwatch_alarm.json"


def _envelope(raw_event: dict) -> str:
    event = normalize_cloudwatch_event(raw_event)
    return json.dumps(
        {
            "schema_version": 1,
            "event": event.model_dump(mode="json"),
            "deduplication_key": "k" * 64,
        },
        sort_keys=True,
    )


class _FakeSession:
    def __init__(self, record=None, *, fail_on_scalar: Exception | None = None):
        self.record = record
        self.fail_on_scalar = fail_on_scalar

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def begin(self):
        return self

    def scalar(self, _stmt):
        if self.fail_on_scalar is not None:
            raise self.fail_on_scalar
        return self.record


class _FakeSessionFactory:
    def __init__(self, record=None, *, fail_on_scalar: Exception | None = None):
        self.record = record
        self.fail_on_scalar = fail_on_scalar

    def __call__(self):
        return _FakeSession(self.record, fail_on_scalar=self.fail_on_scalar)

    def begin(self):
        return _FakeSession(self.record, fail_on_scalar=self.fail_on_scalar)


class _FakeQueue:
    def __init__(
        self,
        messages: list[QueueMessage],
        *,
        ack_error: Exception | None = None,
        retry_error: Exception | None = None,
        dlq_error: Exception | None = None,
    ):
        self.messages = list(messages)
        self.acked: list[QueueMessage] = []
        self.retried: list[tuple[QueueMessage, str]] = []
        self.dead_lettered: list[tuple[QueueMessage, str]] = []
        self.ack_error = ack_error
        self.retry_error = retry_error
        self.dlq_error = dlq_error

    def publish(self, message_id, body):
        raise AssertionError("not used")

    def receive(self, wait_seconds: int = 1):
        return self.messages.pop(0) if self.messages else None

    def acknowledge(self, message: QueueMessage):
        if self.ack_error is not None:
            raise self.ack_error
        self.acked.append(message)

    def retry(self, message: QueueMessage, error: str):
        if self.retry_error is not None:
            raise self.retry_error
        self.retried.append((message, error))

    def dead_letter(self, message: QueueMessage, error: str):
        if self.dlq_error is not None:
            raise self.dlq_error
        self.dead_lettered.append((message, error))


def test_dispatcher_cli_survives_transient_publish_failure_and_stops_cleanly(caplog):
    stop = threading.Event()
    calls = []

    class _FakeDispatcher:
        def dispatch_one(self) -> bool:
            calls.append(len(calls) + 1)
            if len(calls) == 1:
                raise OutboxPublishError(uuid4(), ConnectionError("broker blip"))
            stop.set()
            return True

    with caplog.at_level(logging.WARNING, logger="sentinelops.outbox"):
        run_dispatcher_loop(_FakeDispatcher(), poll_seconds=0, stop_event=stop)

    assert calls == [1, 2]
    assert any("continuing dispatcher loop after publish failure" in r.message for r in caplog.records)


def test_dispatcher_cli_propagates_database_errors():
    stop = threading.Event()

    class _DbFailingDispatcher:
        def dispatch_one(self) -> bool:
            raise OperationalError("SELECT 1", {}, Exception("db down"))

    with pytest.raises(OperationalError):
        run_dispatcher_loop(_DbFailingDispatcher(), poll_seconds=0, stop_event=stop)


def test_dispatcher_rejects_excessively_long_owner():
    with pytest.raises(ValueError, match="invalid dispatcher"):
        OutboxDispatcher(_FakeSessionFactory(), _FakeQueue([]), owner="x" * 92)


def test_worker_processes_and_acknowledges_event():
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    record = SimpleNamespace(processing_status="accepted")
    msg = QueueMessage(uuid4(), _envelope(raw), "tok-1", 1)
    queue = _FakeQueue([msg])
    worker = EventWorker(_FakeSessionFactory(record), queue, max_attempts=3)

    assert worker.process_one() is True
    assert record.processing_status == "processed"
    assert queue.acked == [msg]
    assert queue.retried == []
    assert queue.dead_lettered == []


def test_worker_handles_duplicate_delivery_idempotently():
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    record = SimpleNamespace(processing_status="processed")
    msg = QueueMessage(uuid4(), _envelope(raw), "tok-dup", 2)
    queue = _FakeQueue([msg])
    worker = EventWorker(_FakeSessionFactory(record), queue, max_attempts=3)

    assert worker.process_one() is True
    assert record.processing_status == "processed"
    assert queue.acked == [msg]


def test_worker_dead_letters_permanent_failure():
    msg = QueueMessage(uuid4(), "{not-json", "tok-bad", 1)
    queue = _FakeQueue([msg])
    worker = EventWorker(_FakeSessionFactory(), queue, max_attempts=3)

    assert worker.process_one() is True
    assert len(queue.dead_lettered) == 1
    assert queue.retried == []
    assert queue.acked == []


def test_worker_retries_then_dead_letters_recoverable_failure():
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    record = SimpleNamespace(processing_status="accepted")
    msg_retry = QueueMessage(uuid4(), _envelope(raw), "tok-1", 1)
    msg_final = QueueMessage(uuid4(), _envelope(raw), "tok-2", 3)
    queue = _FakeQueue([msg_retry, msg_final])
    worker = EventWorker(
        _FakeSessionFactory(record, fail_on_scalar=RuntimeError("transient db blip")),
        queue,
        max_attempts=3,
    )

    assert worker.process_one() is True
    assert worker.process_one() is True
    assert len(queue.retried) == 1
    assert queue.retried[0][0] == msg_retry
    assert len(queue.dead_lettered) == 1
    assert queue.dead_lettered[0][0] == msg_final


def test_worker_survives_lost_lease_during_acknowledge(caplog):
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    record = SimpleNamespace(processing_status="accepted")
    msg = QueueMessage(uuid4(), _envelope(raw), "stale-tok", 1)
    queue = _FakeQueue([msg], ack_error=LeaseLostError("lease expired or ownership lost"))
    worker = EventWorker(_FakeSessionFactory(record), queue, max_attempts=3)

    with caplog.at_level(logging.WARNING, logger="sentinelops.worker"):
        assert worker.process_one() is True

    # Must NOT fall through to retry or dead_letter when lease is lost on ack.
    assert queue.retried == []
    assert queue.dead_lettered == []
    assert any("lease lost during acknowledgement" in r.message for r in caplog.records)


def test_worker_survives_lost_lease_during_retry(caplog):
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    msg = QueueMessage(uuid4(), _envelope(raw), "stale-tok", 1)
    queue = _FakeQueue([msg], retry_error=LeaseLostError("lease expired or ownership lost"))
    worker = EventWorker(
        _FakeSessionFactory(fail_on_scalar=RuntimeError("transient failure")),
        queue,
        max_attempts=3,
    )

    with caplog.at_level(logging.WARNING, logger="sentinelops.worker"):
        assert worker.process_one() is True

    assert any("lease lost during retry or dead-letter" in r.message for r in caplog.records)


def test_worker_survives_lost_lease_during_dead_letter(caplog):
    msg = QueueMessage(uuid4(), "{bad", "stale-tok", 1)
    queue = _FakeQueue([msg], dlq_error=LeaseLostError("lease expired or ownership lost"))
    worker = EventWorker(_FakeSessionFactory(), queue, max_attempts=3)

    with caplog.at_level(logging.WARNING, logger="sentinelops.worker"):
        assert worker.process_one() is True

    assert any("lease lost during dead-letter" in r.message for r in caplog.records)


def test_api_returns_503_and_logs_without_exposing_internal_error(caplog, monkeypatch):
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))

    class _BoomRepo:
        def create_from_event(self, _session, _request):
            raise OperationalError(
                "INSERT INTO incidents",
                {},
                Exception("secret-db-internal-detail"),
            )

    import sentinelops.ingestion.api as api_mod

    monkeypatch.setattr(api_mod, "IncidentRepository", _BoomRepo)
    client = TestClient(
        create_app(_FakeSessionFactory(), security_settings=ApiSecuritySettings.for_testing())
    )

    with caplog.at_level(logging.ERROR, logger="sentinelops.ingestion"):
        response = client.post("/api/v1/events/cloudwatch", json=raw)

    assert response.status_code == 503
    assert response.json() == {"detail": {"message": "Incident persistence unavailable"}}
    assert "secret-db-internal-detail" not in response.text
    logs = [r for r in caplog.records if r.message == "incident persistence failed"]
    assert len(logs) == 1
    assert logs[0].event_id == raw["id"]
    assert len(logs[0].deduplication_key) == 64


def test_worker_main_configures_logging(monkeypatch):
    import sentinelops.database.session as session_mod
    import sentinelops.database.settings as db_settings_mod
    import sentinelops.queue.postgres as pg_mod
    import sentinelops.queue.settings as q_settings_mod
    import sentinelops.worker as worker_mod

    configured = {}

    def fake_basic_config(**kwargs):
        configured.update(kwargs)

    class _FakeEngine:
        def dispose(self):
            pass

    monkeypatch.setattr(logging, "basicConfig", fake_basic_config)
    monkeypatch.setattr(
        q_settings_mod.QueueSettings,
        "from_env",
        classmethod(
            lambda cls: cls(
                backend="postgres",
                region="us-east-1",
                queue_url=None,
                dlq_url=None,
                poll_seconds=1,
                batch_size=1,
                visibility_seconds=60,
                lease_seconds=60,
                max_attempts=3,
                backoff_seconds=1.0,
                max_backoff_seconds=10.0,
            )
        ),
    )
    monkeypatch.setattr(
        db_settings_mod.DatabaseSettings,
        "from_env",
        classmethod(lambda cls: cls("127.0.0.1", 5432, "sentinelops_test", "u", "p")),
    )
    monkeypatch.setattr(session_mod, "make_engine", lambda _url, **_kw: _FakeEngine())
    monkeypatch.setattr(session_mod, "make_session_factory", lambda _e: _FakeSessionFactory())
    monkeypatch.setattr(pg_mod, "PostgresQueue", lambda *a, **kw: _FakeQueue([]))
    monkeypatch.setattr(worker_mod.EventWorker, "run", lambda self, _poll: None)
    monkeypatch.setattr(worker_mod, "install_shutdown_handlers", lambda _w: None)

    assert worker_mod.main() == 0
    assert "level" in configured
    assert "format" in configured
