# SentinelOps persistence design

## Architecture and schema

The SentinelOps API validates and normalizes CloudWatch events, then calls `PersistentIncidentService` and `IncidentRepository`. SQLAlchemy 2.x sessions are request-scoped. PostgreSQL is the authority for deduplication. Raw event bodies are not stored in `incidents` or `event_records`, though the normalized event envelope is serialized into `outbox_messages.payload` (and copied to `local_queue_messages.body`) for post-commit dispatch.

```mermaid
erDiagram
  INCIDENTS ||--o{ EVENT_RECORDS : records
  INCIDENTS ||--o{ AUDIT_EVENTS : records
  INCIDENTS ||--o{ OUTBOX_MESSAGES : enqueues
  OUTBOX_MESSAGES ||--o| LOCAL_QUEUE_MESSAGES : dispatches
  INCIDENTS { uuid id PK; string dedupe_key UK; string source; string source_event_id; string account_id; string region; string alarm_name; string resource_ref; string severity; string status; int version; timestamptz opened_at; timestamptz updated_at }
  EVENT_RECORDS { uuid id PK; uuid incident_id FK; string provider_event_id; string event_source; string dedupe_key UK; timestamptz received_at; timestamptz event_timestamp; string processing_status }
  AUDIT_EVENTS { uuid id PK; uuid incident_id FK; string actor; string action; timestamptz occurred_at; string correlation_id; string payload_hash }
  OUTBOX_MESSAGES { uuid id PK; uuid incident_id FK; string dedupe_key UK; text payload; string status; int attempts; timestamptz created_at; timestamptz published_at; string lease_owner; timestamptz lease_expires_at; timestamptz next_attempt_at; string last_error }
  LOCAL_QUEUE_MESSAGES { uuid id PK; uuid outbox_id FK; text body; string state; int attempts; timestamptz available_at; string lease_owner; string lease_token; timestamptz lease_expires_at; string last_error }
```

UUID primary keys use PostgreSQL UUID, and event times use timezone-aware timestamps. `incidents.dedupe_key`, `event_records.dedupe_key`, `outbox_messages.dedupe_key`, and `local_queue_messages.outbox_id` have unique constraints. Child rows reference their parent with `ON DELETE CASCADE`; indexes support incident, chronological audit, outbox status/created, and local queue visibility queries. Database defaults set timestamps, initial status/state, attempts, and version.

## Idempotency and transaction boundary

The deterministic SHA-256 key combines AWS account, region, provider source, and provider event ID. This prevents repeated delivery of one event from creating multiple incidents. It does not correlate separate alarm transitions into a broader incident; that requires a later, explicit correlation policy.

The repository issues PostgreSQL `INSERT ... ON CONFLICT DO NOTHING` against `uq_incidents_dedupe_key` with `RETURNING id`. A creator inserts its `EventRecord` (with `processing_status="accepted"`) and `OutboxMessage` (containing a versioned normalized event envelope) in the same transaction. A competing request waits for the unique index conflict to resolve, then retrieves the existing incident ID and returns `duplicate`. If the competing transaction rolls back, the waiting request can create the incident. Commit is the success boundary; failures propagate and the API returns 503. Session dependency closure rolls back uncommitted work. This is retry-safe idempotency and at-least-once outbox dispatch, not exactly-once delivery.

## Migration and local/test isolation

Alembic is configured independently at `sentinelops/alembic.ini`; revisions are under `sentinelops/migrations`. With the development database environment configured, run `alembic -c sentinelops/alembic.ini upgrade head`. A migration is verified only after it has actually completed against PostgreSQL.

Compose reads `SENTINELOPS_DB_NAME`, `SENTINELOPS_DB_USER`, `SENTINELOPS_DB_PASSWORD`, and optional `SENTINELOPS_DB_PORT`; the API additionally needs `SENTINELOPS_DB_HOST`. Use a local-only password in the shell. The test suite reads `SENTINELOPS_TEST_DATABASE_URL`, and its fixture requires the database name to contain `test` before dropping/recreating SentinelOps tables. Never point this variable at development or production data. PostgreSQL concurrency tests must use PostgreSQL, not SQLite.

## Failure handling and limitations

Invalid provider events return 422. Database errors return 503 rather than being acknowledged, logging the exception server-side (`event_id` and `deduplication_key`) without exposing internal details to clients. Database outage, constraint violations, or transaction failures prevent acceptance. Revisions `0001_initial`, `0002_outbox`, and `0003_local_queue_leases` implement the incident, event, audit, transactional outbox, dispatcher lease, and durable local queue schema; see [QUEUE_DESIGN.md](QUEUE_DESIGN.md) for queue, retry, DLQ, and crash-recovery details.

Remaining limitations: no API authentication, no `/health` or `/ready` endpoint wired into the FastAPI app (though `check_database_health()` exists), no incident correlation across distinct events, no exactly-once guarantee, and `IncidentRepository.create_from_event()` assumes the passed `Session` does not already have an active transaction (`with session.begin()`). Application startup requires explicit environment configuration. Persistence tests in `sentinelops/tests/test_persistence.py` (20 tests) pass against `sentinelops_test` (`0003_local_queue_leases`); note that `test_unique_constraint_and_foreign_keys` only asserts the unique constraint, and the HTTP 503 database failure path is tested in `sentinelops/tests/test_reliability_units.py`.
