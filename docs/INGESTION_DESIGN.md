# SentinelOps event ingestion design

This document describes the independent ingestion milestone under `sentinelops/`. It does not describe or alter the inherited Beacon runtime. In Phase 1, ingestion validated and normalized a supported EventBridge CloudWatch alarm state-change event behind a publisher port (`InMemoryEventPublisher` remains in `sentinelops/ingestion/publisher.py` as a local non-durable adapter). In Phase 2, the FastAPI ingestion API (`sentinelops/ingestion/api.py`) was wired to `PersistentIncidentService` and `IncidentRepository`, which persist `Incident`, `EventRecord`, and `OutboxMessage` atomically in PostgreSQL for post-commit at-least-once dispatch (see [PERSISTENCE_DESIGN.md](PERSISTENCE_DESIGN.md) and [QUEUE_DESIGN.md](QUEUE_DESIGN.md)). It does not connect to live AWS services or guarantee exactly-once delivery.

## Architecture and request lifecycle

```mermaid
sequenceDiagram
  participant C as CloudWatch / EventBridge caller
  participant API as FastAPI ingestion API
  participant V as Pydantic contract + normalizer
  participant S as PersistentIncidentService / Repository
  participant DB as PostgreSQL (TX)
  C->>API: POST /api/v1/events/cloudwatch
  API->>V: validate envelope and supported alarm state
  V-->>API: normalized operational event
  API->>API: derive stable SHA-256 deduplication key
  API->>S: create_from_event(session, request)
  S->>DB: insert Incident + EventRecord + OutboxMessage (ON CONFLICT DO NOTHING)
  DB-->>S: incident_id, duplicate flag
  S-->>API: CreateIncidentResult
  API-->>C: 200 accepted/duplicate (422 validation, 503 DB error)
```

The request model currently accepts the EventBridge envelope for `source=aws.cloudwatch` and `detail-type=CloudWatch Alarm State Change`. Normalization extracts alarm name, first resource ARN, state/reason, account, region, timestamp and event ID. Alarm state maps to a coarse severity (`ALARM` → `critical`, `OK` → `low`, insufficient data → `unknown`). This mapping is intentionally simple and should become an explicit policy when more event classes are supported.

## Contracts and validation

- Incoming envelope requires version, nonempty event ID, supported source and detail type, 12-digit account ID, timezone-aware timestamp, nonempty region, at least one nonempty resource, and a detail object.
- Normalization requires nonempty `detail.alarmName` and a supported state value (`ALARM`, `OK`, or `INSUFFICIENT_DATA`). The reason must be text.
- Normalized events carry event identity, source, account, region, alarm, resource, severity, aware timestamp, description and sanitized metadata. Raw payload is not copied into the response or persisted by this milestone.
- Invalid contracts and unsupported values produce HTTP 422 with a meaningful detail object. Malformed JSON is rejected by FastAPI before the route.
- Event IDs/description lengths are bounded only where declared by the model. Add payload size limits and stricter allowlists before exposing the endpoint publicly.

## Deduplication and incident creation

The deterministic key is SHA-256 over account, region, source and provider event ID. It is stable across JSON key ordering and separates events from different accounts/regions. This is transport-event deduplication; it does not merge distinct provider events that describe the same underlying alarm episode.

`IncidentCreateRequest` binds a normalized event to an idempotency key. `PersistentIncidentService` delegates to `IncidentRepository`, where a PostgreSQL unique constraint on `incidents.dedupe_key` (committed transactionally with `EventRecord` and `OutboxMessage`) arbitrates concurrent and retried requests. API behavior is derived from the persisted result (`accepted` or `duplicate`). `InMemoryEventPublisher` remains only as a legacy local non-durable port example; it is not used by the API route.

## Errors and queue integration

Validation errors return 422. Persistence errors return 503 while logging the exception server-side (`event_id`, `deduplication_key`) without exposing internal details to clients. Committed outbox messages are dispatched asynchronously by `OutboxDispatcher` to either `PostgresQueue` (`local_queue_messages`) or `SQSQueue`. Delivery is at-least-once, never exactly-once; consumers must remain idempotent, and SQS requires a configured DLQ/redrive policy. AWS SQS behavior currently has mock-only unit test coverage (`sentinelops/tests/test_queue.py`) and has not been verified against live AWS.

The route currently returns 200 for both accepted and duplicate outcomes. Contract and normalization tests (`sentinelops/tests/test_ingestion_contracts.py`) pass without a database; API persistence tests live in `sentinelops/tests/test_persistence.py` and require `SENTINELOPS_TEST_DATABASE_URL`.

## Security considerations

All `/api/v1/*` routes now enforce fail-closed scoped API-key authentication (`SENTINELOPS_AUTH_ENABLED=true` required in `production`) with separate `ingest` and `read` keys (`>= 32` characters, distinct in production) presented via `X-API-Key` or `Authorization: Bearer` headers (never query parameters). Constant-time UTF-8 `hmac.compare_digest` comparisons, strict duplicate/conflicting/non-ASCII header rejection (`401`), strict ASCII `Content-Length` and streamed body limits (`400`/`413`), bounded per-process sliding-window rate limiting with HMAC-SHA256 bucket fingerprinting (`429`), strict API CSP (`default-src 'none'`), `Cache-Control: no-store`, and HSTS in production are enforced centrally in `sentinelops/ingestion/security.py`.

Public endpoints outside `/api/v1/*` are strictly limited to:
- Health & readiness: `GET /health`, `GET /health/live`, `GET /health/ready`
- Non-secret runtime capabilities: `GET /api/system/capabilities` (rate-limited, allowlisted booleans/strings only)
- Isolated Demo Mode: `/api/demo/*` (ephemeral in-memory store, explicitly tagged `data_label: "DEMO DATA"`, zero PostgreSQL access, zero background jobs, zero AWS calls, separate IP rate limits)

Additional production hardening items still recommended before high-volume external AWS traffic include private EventBridge/VPC integration or workload identity, distributed rate limiting across replicas, account/region allowlists, ARN shape validation, and explicit PII/description redaction policies. CORS is not an API security control.

## Dependency choices

The repository root package metadata belongs to Beacon, so this milestone does not edit its dependency lists. For an independent service environment, use a lockfile and stable compatible pins, for example Python 3.12 with FastAPI 0.115.12, Pydantic 2.11.5, SQLAlchemy 2.0.41, Alembic 1.16.1, psycopg 3.2.9, boto3 1.38.36 (future SQS/EventBridge adapters), pytest 8.4.0 and httpx 0.28.1. FastAPI/Pydantic v2 integration is used directly; async database/queue dependencies are deferred until their adapters are implemented. Re-evaluate and lock versions at environment setup rather than mixing these pins into the inherited project metadata.
