# SentinelOps queue and worker design

Phase 2 implements a transactional outbox, a durable PostgreSQL local queue, an SQS adapter, and an idempotent worker. It does not add incident lifecycle, AI, evidence collection, approvals, or remediation.

## Architecture and ownership

```mermaid
flowchart LR
  API[FastAPI ingestion] --> TX[(PostgreSQL transaction)]
  TX --> I[Incident]
  TX --> E[EventRecord]
  TX --> O[OutboxMessage]
  O --> D[Outbox dispatcher]
  D -->|SENTINELOPS_QUEUE_BACKEND=postgres| LQ[(LocalQueueMessage)]
  D -->|SENTINELOPS_QUEUE_BACKEND=sqs| SQS[AWS SQS]
  LQ --> LW[Local worker]
  SQS --> SW[SQS worker]
```

The API never publishes to a broker directly. The repository commits incident, event record, and outbox row atomically. A single configured dispatcher claims outbox records and selects exactly one backend. The local worker reads only `local_queue_messages`; SQS workers read only SQS. Do not run both dispatchers against one outbox unless intentional fan-out is designed.

## Outbox transaction and delivery semantics

`outbox_messages` has a unique event dedupe key, JSON payload, status, attempt counter, due time, lease owner/expiry, timestamps, and last error. The API transaction inserts this row alongside the incident and EventRecord. Rollback removes all three. The dispatcher claims pending or expired-lease rows using `FOR UPDATE SKIP LOCKED`, records a lease and attempt, then publishes outside that transaction. Local publication inserts `local_queue_messages` with a unique `outbox_id`; re-dispatch after a crash is an idempotent insert. SQS sends can be duplicated if a process crashes after send and before marking the outbox published. Consumers must be idempotent; delivery is at least once, never exactly once.

## Local queue lifecycle

`local_queue_messages` stores a durable body, state, attempts, available time, lease owner/token/expiry, and error. A worker claims one due row atomically using row locking and `SKIP LOCKED`. Expired processing leases become claimable. Acknowledgement requires the current receipt token. Failures schedule bounded exponential retry; attempts reaching the configured maximum move the row to `dead`. This table is the local dead-letter store. A crash after processing DB commit but before ack causes redelivery; the EventRecord status check makes repeat processing a no-op before acknowledgement.

## SQS behavior

`SQSQueue` supports long polling (up to 20 seconds), visibility timeout, message deletion on ack, visibility reset on retry, and explicit forwarding to a configured DLQ URL after the retry limit. The source queue should also have a redrive policy as defense in depth. Queue URL, DLQ URL, region, and visibility are environment configured. AWS resources/IAM are not created here and AWS behavior has only mock coverage, not live verification.

## Retry, lease recovery, and errors

Local queue and dispatcher use bounded exponential backoff: `min(initial * 2^(attempt-1), maximum)`.

- **Single authoritative clock**: Both `OutboxDispatcher` and `PostgresQueue` evaluate due times and lease expiry using PostgreSQL's `func.now()` rather than Python-process UTC time, preventing host/container clock skew from hiding newly inserted rows or distorting lease checks.
- **Dispatcher (`OutboxDispatcher`)**: Before claiming a pending or expired `dispatching` row, `dispatch_one()` marks rows with `attempts >= max_attempts` (when `next_attempt_at <= now` and lease is null or expired) as `failed` using a `FOR UPDATE SKIP LOCKED` subquery, clearing `lease_owner` and `lease_expires_at` and preserving any prior `last_error`. Claims run in a short transaction with `FOR UPDATE SKIP LOCKED`, assign `lease_owner = "{owner}:{uuid4}"` (`owner` validated `<= 91` chars), increment `attempts`, and commit before calling `queue.publish()`. Both the success (`published`) and exception (`pending` with backoff, or `failed` at `max_attempts`) updates re-verify `id`, `status == "dispatching"`, `lease_owner`, and `lease_expires_at > now` under `FOR UPDATE`, logging warnings if lease ownership was lost. Publish failures raise `OutboxPublishError` after retry state is committed so `dispatcher_cli.py` can continue polling while database errors still propagate unwrapped.
- **Local queue (`PostgresQueue`)**: Before claiming a row, `receive()` moves exhausted rows (`attempts >= max_attempts`, `available_at <= now`, lease null or expired) to `state="dead"` using a `FOR UPDATE SKIP LOCKED` subquery, clears lease fields, and records `"Maximum attempts exceeded"` when `last_error` is null. Claims run under `FOR UPDATE SKIP LOCKED` with a fresh UUID4 `lease_token`. `acknowledge()`, `retry()`, and `dead_letter()` each require matching `outbox_id`, `lease_token`, `state="processing"`, and `lease_expires_at > func.now()`, raising `LeaseLostError` (a `RuntimeError` subclass) if `rowcount != 1`.
- **Worker (`EventWorker`)**: Malformed or schema-invalid payloads (`ValidationError`, `ValueError`, `KeyError`, `JSONDecodeError`) are dead-lettered immediately. Other exceptions retry until `message.attempts >= max_attempts`, then dead-letter. `acknowledge()` is separated from the processing `try/except`; `LeaseLostError` on `acknowledge()`, `retry()`, or `dead_letter()` is logged as a warning without crashing the worker loop or clobbering another worker's lease. `worker.py::main()` configures logging via `logging.basicConfig()`. Logs carry message/event ID and attempt count, not raw payloads.
- **SQS (`SQSQueue`)**: Uses `ApproximateReceiveCount` as the attempt count; its source queue visibility timeout must exceed normal worker processing duration.

## Current limitations and known gaps

- **SQS malformed IDs**: When `SQSQueue.receive()` raises `ValueError` for a missing or invalid `sentinelops_id`, the message is neither acknowledged nor dead-lettered and relies on an AWS redrive policy to avoid infinite redelivery.
- **State naming**: `local_queue_messages.state` uses `"published"` to represent worker-acknowledged messages.
- **No live AWS verification**: `SQSQueue` has only deterministic mock coverage (`FakeSQS`), not live AWS SQS/IAM/redrive testing.
- **Single-process HTTP API**: No authentication, rate limiting, or `/health`/`/ready` endpoint wired yet (local development posture).

## Configuration

Database: `SENTINELOPS_DB_HOST`, `SENTINELOPS_DB_NAME`, `SENTINELOPS_DB_USER`, `SENTINELOPS_DB_PASSWORD`, optional `SENTINELOPS_DB_PORT`.

Queue/worker: `SENTINELOPS_QUEUE_BACKEND=postgres|sqs` (default `postgres`), `SENTINELOPS_MAX_ATTEMPTS`, `SENTINELOPS_RETRY_BACKOFF_SECONDS`, `SENTINELOPS_RETRY_MAX_BACKOFF_SECONDS`, `SENTINELOPS_LEASE_SECONDS`, `SENTINELOPS_VISIBILITY_SECONDS`, `SENTINELOPS_POLL_SECONDS`, `SENTINELOPS_BATCH_SIZE`, `AWS_REGION`, `SENTINELOPS_SQS_QUEUE_URL`, `SENTINELOPS_SQS_DLQ_URL`. SQS backend rejects missing queue/DLQ URLs. Defaults are bounded; numeric values are validated at startup.

## Local setup and commands (PowerShell)

Set a local-only password in the shell (never commit it), plus DB name/user/port, then:

```powershell
docker compose -f sentinelops/docker-compose.yml up -d
$env:SENTINELOPS_DB_HOST = "127.0.0.1"
$env:SENTINELOPS_DB_NAME = "sentinelops"
$env:SENTINELOPS_DB_USER = "sentinelops"
$env:SENTINELOPS_DB_PORT = "5432"
alembic -c sentinelops/alembic.ini upgrade head
python -m uvicorn sentinelops.main:app --reload
python -m sentinelops.queue.dispatcher_cli
python -m sentinelops.worker
```

The three long-running commands belong in separate terminals. Submit the fixture from another PowerShell window:

```powershell
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/v1/events/cloudwatch -ContentType "application/json" -InFile sentinelops/tests/fixtures/cloudwatch_alarm.json
```

Inspect records using psql or a SQL client:

```sql
SELECT id, status, dedupe_key FROM incidents ORDER BY opened_at DESC;
SELECT id, status, attempts, next_attempt_at, last_error FROM outbox_messages ORDER BY created_at DESC;
SELECT id, state, attempts, available_at, last_error FROM local_queue_messages ORDER BY available_at DESC;
SELECT dedupe_key, processing_status FROM event_records ORDER BY received_at DESC;
```

Test with `python -m pytest sentinelops/tests -q`. For PostgreSQL tests, set `SENTINELOPS_TEST_DATABASE_URL` to a dedicated database named with `test`; never point tests at `sentinelops`.

## Current verification and limitations

- **Unit tests (passing)**: `test_ingestion_contracts.py` (9), `test_queue.py` (5, mocked `FakeSQS`), and `test_reliability_units.py` (12, covering dispatcher CLI resilience/DB-error propagation, worker processing/idempotency/retry/DLQ/lost-lease handling, worker logging setup, and API HTTP 503 logging/redaction).
- **PostgreSQL integration tests (verified live on `sentinelops_test`)**: `test_persistence.py` (20 tests, verified twice consecutively — `46 passed, 0 failed` across the full suite) covering incident creation, duplicates, concurrency, rollback, API acceptance/duplicate, DB config/connection failure, `PostgresQueue` ack/expired-lease/stale-receipt reclaim/idempotent publish/worker crash recovery, `OutboxDispatcher` success/backoff/max-attempts/lost-lease/concurrent disjoint claims/crash recovery, and end-to-end CloudWatch → API → DB → outbox → dispatcher → local queue → worker → processed.
- **Migrations**: `alembic -c sentinelops/alembic.ini current` verified at `0003_local_queue_leases (head)` on `sentinelops_test`.
- **Not verified**: Live AWS SQS, IAM, and redrive-policy behavior (mocked SQS tests are **not** real AWS integration tests).
- The local queue is PostgreSQL-backed, not an in-memory durability claim.
