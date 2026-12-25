# SentinelOps Phase 3 — Evidence Collection & Investigation Foundation Design

> **Status:** **Implemented and verified locally** against PostgreSQL `16.9` (`sentinelops_test`, Alembic head `0004_evidence_collection`, `71/71` tests passing across two consecutive runs). Live AWS CloudWatch API calls have **not** been tested yet (all collector tests use deterministic mocked clients; `SENTINELOPS_EVIDENCE_BACKEND` defaults to `disabled`).
> AI investigation and cloud remediation remain **out of scope** for Phase 3.

### Implemented State Transitions

| Outcome | `evidence_collection_runs.status` | `incidents.status` | `event_records.processing_status` | Queue action |
|---|---|---|---|---|
| Claimed / in progress | `collecting` | `collecting_evidence` | `accepted` | Lease held (no DB lock across AWS calls) |
| All collectors succeeded (`collected`/`empty`) | `complete` | `evidence_ready` | `processed` | `acknowledge()` |
| Some succeeded, retryable failure & attempts remain | `partial` | *(remains `collecting_evidence`)* | `accepted` | `retry()` (skips already-succeeded collectors) |
| Some succeeded, permanent failure or attempts exhausted | `partial` | `evidence_partial` | `evidence_partial` | `acknowledge()` |
| All failed, retryable & attempts remain | `failed` | *(remains `collecting_evidence`)* | `accepted` | `retry()` |
| All failed, permanent or attempts exhausted | `failed` | `evidence_failed` | `evidence_failed` | `acknowledge()` |
| Zero matching collectors | `unsupported` | `evidence_unsupported` | `unsupported` | `acknowledge()` |

---

## 1. Current Architecture Findings

Based on direct inspection of the entire `sentinelops/` package (Phase 1 & Phase 2, verified at `46/46` passing tests against PostgreSQL `16.9` at Alembic head `0003_local_queue_leases`):

| Area | Current Implementation | Key Observations |
|---|---|---|
| Event contracts | `sentinelops/ingestion/schemas.py`, `validators.py`, `normalizer.py` | Validates `CloudWatchAlarmEvent` (`source="aws.cloudwatch"`, `detail-type="CloudWatch Alarm State Change"`). Outputs frozen `NormalizedOperationalEvent` with `account_id`, `region`, `alarm_name`, `resource_identifier` (`resources[0]`), `severity`, `occurred_at`, `description`, and `metadata={"alarm_state", "resources"}`. Drops `detail.configuration` if present. |
| API | `sentinelops/ingestion/api.py`, `sentinelops/main.py` | Exposes only `POST /api/v1/events/cloudwatch`. Logs HTTP 503 exceptions with `event_id` and `deduplication_key`. No read/incident/evidence endpoints, no `/health` or `/ready` endpoint, and no auth yet. |
| Persistence models | `sentinelops/database/models.py` | Defines `Incident`, `EventRecord`, `AuditEvent`, `OutboxMessage`, and `LocalQueueMessage`. `Incident.status` stays `"received"` indefinitely (`version=1`). `EventRecord.processing_status` moves `"accepted"` → `"processed"`. **`AuditEvent` exists in schema (`0001_initial`) but is never written anywhere yet.** |
| Repository | `sentinelops/database/repository.py` | `IncidentRepository.create_from_event()` atomically inserts `Incident` + `EventRecord` + `OutboxMessage` using `INSERT ... ON CONFLICT DO NOTHING` on `uq_incidents_dedupe_key`. Assumes caller passes a `Session` without an active transaction. |
| Queue & outbox | `sentinelops/queue/{contracts,postgres,dispatcher,dispatcher_cli,sqs,settings}.py` | At-least-once delivery with PostgreSQL `func.now()` as single authoritative clock, `FOR UPDATE SKIP LOCKED` claims and exhausted-row cleanup, `LeaseLostError`, `OutboxPublishError`, bounded exponential backoff, and crash recovery. `SQSQueue` imports `boto3` lazily; `boto3` is not installed in `.venv` and live AWS SQS is unverified. |
| Worker | `sentinelops/worker.py` | `EventWorker.process_one()` updates `EventRecord.processing_status = "processed"` inside a single short DB transaction, then calls `queue.acknowledge()` outside the transaction. Handles `LeaseLostError` cleanly. Line 38 contains placeholder comment `# Evidence/investigation stages attach here in later phases.` |
| Configuration | `sentinelops/config/settings.py`, `database/settings.py`, `queue/settings.py` | Pure env-backed dataclasses/Pydantic config with startup validation. No evidence-collector timeout, size-cap, or AWS role configuration exists yet. |
| Resource reference | `sentinelops/tests/fixtures/cloudwatch_alarm.json` | `resources[0]` is a CloudWatch **alarm ARN** (`arn:aws:cloudwatch:us-east-1:123456789012:alarm:...`), not the underlying compute/database resource ARN. Metric definitions must therefore be looked up via `DescribeAlarms` (or parsed from validated event metadata when present). |

---

## 2. Existing Reusable Components

Phase 3 should reuse these Phase 1/2 components directly without redesigning them:

- **Validation primitives:** `sentinelops/ingestion/validators.py` (`validate_account_id`, `validate_aware_timestamp`).
- **Event contract:** `NormalizedOperationalEvent` — carries the incident identity (`account_id`, `region`, `source`, `alarm_name`, `resource_identifier`, `occurred_at`, `metadata`).
- **Database lifecycle:** `make_engine`, `make_session_factory`, `get_session`, `check_database_health` in `sentinelops/database/session.py`.
- **Database clock discipline:** PostgreSQL `func.now()` for all collection timestamps, run locks, and expiry checks (preserving the clock-skew fix from Phase 2).
- **Existing `audit_events` table:** `AuditEvent` model and `ix_audit_events_incident_occurred` index are already migrated in `0001_initial` and can record collection start/completion/failure events immediately.
- **Queue / retry / crash-recovery backbone:** `PostgresQueue`, `OutboxDispatcher`, `EventWorker`, `LeaseLostError`, and `MessageQueue` already provide durable at-least-once execution, lease ownership, bounded retries, and DLQ handling.
- **Lazy AWS SDK pattern:** `SQSQueue`'s lazy `boto3` import with optional injected client keeps unit and PostgreSQL integration tests deterministic with zero AWS dependency.
- **Test fixtures & harness:** `sentinelops/tests/fixtures/cloudwatch_alarm.json` and the `sentinelops_test` database fixture guard.

---

## 3. Missing Functionality

1. **No evidence domain contracts** (normalized evidence item, collection status, provenance, error classification, bounded observation window).
2. **No collector protocol or registry** (selecting read-only collectors by event source and resource type).
3. **No AWS read-only collectors** (or fake/stub provider adapters for deterministic tests).
4. **No evidence persistence tables** (`evidence_collection_runs` and `evidence_items`) or repository.
5. **No incident status lifecycle transitions** (`received` → `collecting_evidence` → `evidence_ready` / `evidence_partial` / `evidence_failed`).
6. **No audit writer** populating the existing `audit_events` table.
7. **No evidence configuration settings** (per-collector timeout, total run timeout, max payload bytes, observation lookback window, enabled collectors allowlist, optional AWS read-only endpoint/region settings).
8. **No collection orchestration** separating external read-only API calls from DB row-lock transactions.
9. **No read API endpoints** to inspect an incident, its collection runs, and collected evidence items (optional for Phase 3 MVP).
10. **No `EventWorker` integration** that keeps an incident out of `evidence_ready` / `processed` when collection fails or only partially succeeds.

---

## 4. Proposed Evidence Collection Architecture

```mermaid
flowchart LR
  W[EventWorker] --> SVC[EvidenceCollectionService]
  SVC --> DB1[(DB TX 1: claim run & load Incident)]
  SVC --> REG[CollectorRegistry]
  REG --> C1[CloudWatchAlarmMetadataCollector]
  REG --> C2[CloudWatchMetricsCollector]
  REG --> C3[CloudWatchAlarmHistoryCollector]
  SVC --> NORM[Normalizer, Sanitizer & Size/Hash Guard]
  NORM --> DB2[(DB TX 2: persist EvidenceItems, run status, Incident status, AuditEvent)]
```

### A. Provider-Independent Evidence Collector Interface

```python
class EvidenceCollector(Protocol):
    collector_id: str          # e.g. "aws.cloudwatch.alarm_metadata"
    version: str               # e.g. "1.0"
    evidence_type: str         # e.g. "alarm_metadata"
    provider: str              # e.g. "aws"

    def supports(self, context: CollectionContext) -> bool: ...
    def collect(self, context: CollectionContext, limits: CollectionLimits) -> list[CollectedEvidenceDraft]: ...
```

- `CollectionContext` (frozen Pydantic/dataclass): `incident_id`, `run_id`, `event_source`, `account_id`, `region`, `alarm_name`, `resource_ref`, `occurred_at`, `window_start`, `window_end`, `correlation_id`.
- `CollectionLimits` (frozen): `timeout_seconds`, `max_items`, `max_payload_bytes`, `max_string_length`.
- Collectors return normalized drafts or raise typed errors (`RetryableCollectionError`, `PermanentCollectionError`, `CollectionTimeoutError`) — never raw SDK exceptions leaking credentials or internal URLs.
- External clients are injected via constructor (lazy `boto3` only when `client is None`), preserving offline testability.

### B. Evidence Collector Registry

- Explicit, static allowlist registration (`CollectorRegistry.register(collector)`).
- Rejects duplicate `collector_id` values and refuses dynamic import/reflection driven by cloud event content.
- `registry.select(context)` returns matching collectors in deterministic sorted order (`collector_id`).
- If zero collectors match an unsupported source/resource type, the run completes explicitly with status `unsupported` (never silently marked `complete` or `investigated`).
- An environment allowlist (`SENTINELOPS_ENABLED_COLLECTORS`) restricts which registered collectors may run.

### C. MVP Evidence Types (Prioritized)

Start with **three small, high-signal, read-only CloudWatch collectors** tied directly to the existing Phase 1 event contract:

1. **`aws.cloudwatch.alarm_metadata` (`alarm_metadata`)** — Read-only `cloudwatch:DescribeAlarms` for `alarm_name`. Captures alarm ARN, metric namespace/name/dimensions/statistic/period, threshold, comparison operator, evaluation periods, current state, and alarm description. Discovers metric inputs for collector #2.
2. **`aws.cloudwatch.metric_observations` (`metric_observations`)** — Read-only `cloudwatch:GetMetricData` over a bounded window around `occurred_at` (e.g., `occurred_at - 60m` to `occurred_at + 10m`, capped datapoint count). Uses the metric descriptor from collector #1 (passed via typed in-memory context, never unvalidated strings).
3. **`aws.cloudwatch.alarm_history` (`alarm_history`)** — Read-only `cloudwatch:DescribeAlarmHistory` (`HistoryItemType="StateUpdate"`) over the same bounded lookback window, capped to the most recent `N` entries (e.g., `25`).

**Deferred until post-MVP Phase 3.x:**
- Generic AWS resource metadata (`ec2:Describe*`, `ecs:DescribeServices`, `rds:DescribeDBInstances`) — requires reliable resource-ARN extraction from alarm dimensions.
- CloudWatch Logs (`logs:FilterLogEvents`) — higher payload volume, stricter PII/secret redaction and prompt-injection exposure.
- CloudTrail / operational change events — requires dedicated event filtering and IAM scoping.

### D. Normalized Evidence Contract

Every persisted evidence record uses a strict, frozen Pydantic model (`NormalizedEvidenceItem`):

| Field | Type | Notes |
|---|---|---|
| `id` | `UUID` | Unique evidence item identifier |
| `incident_id` | `UUID` | Foreign key to `incidents.id` |
| `run_id` | `UUID` | Foreign key to `evidence_collection_runs.id` |
| `evidence_type` | `str` | Enum/allowlist (e.g., `alarm_metadata`, `metric_observations`, `alarm_history`) |
| `provider` | `str` | e.g., `aws` |
| `collector_id` | `str` | Registered collector identifier |
| `collector_version` | `str` | Version string for reproducibility |
| `resource_ref` | `str` | Target resource or alarm ARN (`<= 1024` chars) |
| `collected_at` | `datetime` | Timezone-aware UTC timestamp (from PostgreSQL `func.now()` on persist) |
| `observation_start` | `datetime \| None` | Start of observation window (UTC, aware) |
| `observation_end` | `datetime \| None` | End of observation window (UTC, aware) |
| `status` | `Literal` | `collected`, `empty`, `partial`, `failed`, `timeout`, `unsupported` |
| `payload` | `dict[str, Any]` | Validated, sanitized, bounded JSON structure (`<= max_payload_bytes`) |
| `payload_hash` | `str` | SHA-256 hex digest of canonical serialized `payload` (`sort_keys=True`) |
| `truncated` | `bool` | `True` when items or strings were trimmed to enforce bounds |
| `error_code` | `str \| None` | Safe categorized error code (e.g., `THROTTLED`, `ACCESS_DENIED`, `TIMEOUT`) |
| `error_message` | `str \| None` | Sanitized, bounded error summary (`<= 1024` chars, no secrets/tracebacks) |
| `provenance` | `dict[str, Any]` | Safe source metadata: `account_id`, `region`, `api_operation`, `request_id` (if returned), `schema_version` |
| `dedupe_key` | `str` | Deterministic SHA-256 over `(incident_id, event_id, collector_id, collector_version, observation_start, observation_end, resource_ref)` for idempotent persistence |

---

## 5. Proposed Directory Structure

Keep everything isolated under `sentinelops/`:

```text
sentinelops/
  evidence/
    __init__.py
    contracts.py          # CollectionContext, CollectionLimits, NormalizedEvidenceItem, typed errors
    settings.py           # EvidenceSettings (env-backed timeouts, bounds, lookback, allowlist)
    registry.py           # CollectorRegistry (static allowlist, deterministic selection)
    sanitizer.py          # Size bounds, string truncation, control-char stripping, SHA-256 hashing
    repository.py         # EvidenceRepository (run claims, idempotent item upsert, audit writes)
    service.py            # EvidenceCollectionService (orchestrates collectors outside DB locks)
    collectors/
      __init__.py
      cloudwatch_alarm.py # Alarm metadata, metric observations, alarm history (lazy boto3)
  tests/
    test_evidence_contracts.py
    test_evidence_registry.py
    test_evidence_collectors.py
    test_evidence_persistence.py
```

---

## 6. Database Schema Changes (Migration `0004_evidence_collection` — Planned)

A new PostgreSQL migration (`down_revision = "0003_local_queue_leases"`) is justified so evidence items and collection runs are queryable, relational, auditable, and idempotent without overloading `incidents` or `event_records`. Large external object storage (e.g., S3) is intentionally **deferred**; strict per-item byte caps (default `64 KiB`) keep PostgreSQL rows compact and predictable.

### Table: `evidence_collection_runs`

| Column | Type | Constraints / Notes |
|---|---|---|
| `id` | `UUID` | PK |
| `incident_id` | `UUID` | FK `incidents.id ON DELETE CASCADE`, NOT NULL |
| `event_record_id` | `UUID` | FK `event_records.id ON DELETE CASCADE`, NOT NULL |
| `idempotency_key` | `String(64)` | UNIQUE (`uq_evidence_runs_idempotency_key`), NOT NULL — SHA-256 of `(incident_id, event_record_id, window, collector_set_version)` |
| `status` | `String(24)` | NOT NULL (`pending`, `collecting`, `complete`, `partial`, `failed`, `unsupported`) |
| `requested_collectors` | `Integer` | NOT NULL, default `0` |
| `succeeded_collectors` | `Integer` | NOT NULL, default `0` |
| `failed_collectors` | `Integer` | NOT NULL, default `0` |
| `attempts` | `Integer` | NOT NULL, default `0` |
| `started_at` | `DateTime(tz)` | nullable |
| `completed_at` | `DateTime(tz)` | nullable |
| `error_summary` | `String(1024)` | nullable (sanitized) |
| `created_at` | `DateTime(tz)` | NOT NULL, `server_default=func.now()` |
| `updated_at` | `DateTime(tz)` | NOT NULL, `server_default=func.now()` |

Indexes: `ix_evidence_runs_incident_status (incident_id, status)`.

### Table: `evidence_items`

| Column | Type | Constraints / Notes |
|---|---|---|
| `id` | `UUID` | PK |
| `incident_id` | `UUID` | FK `incidents.id ON DELETE CASCADE`, NOT NULL |
| `run_id` | `UUID` | FK `evidence_collection_runs.id ON DELETE CASCADE`, NOT NULL |
| `dedupe_key` | `String(64)` | UNIQUE (`uq_evidence_items_dedupe_key`), NOT NULL |
| `evidence_type` | `String(64)` | NOT NULL |
| `provider` | `String(32)` | NOT NULL |
| `collector_id` | `String(128)` | NOT NULL |
| `collector_version` | `String(32)` | NOT NULL |
| `resource_ref` | `String(1024)` | NOT NULL |
| `status` | `String(24)` | NOT NULL (`collected`, `empty`, `partial`, `failed`, `timeout`, `unsupported`) |
| `collected_at` | `DateTime(tz)` | NOT NULL, `server_default=func.now()` |
| `observation_start` | `DateTime(tz)` | nullable |
| `observation_end` | `DateTime(tz)` | nullable |
| `payload_json` | `JSONB` | NOT NULL (bounded `<= max_payload_bytes`, default `64 KiB`) |
| `payload_hash` | `String(64)` | NOT NULL (SHA-256 of canonical JSON) |
| `truncated` | `Boolean` | NOT NULL, default `false` |
| `error_code` | `String(64)` | nullable |
| `error_message` | `String(1024)` | nullable |
| `provenance_json` | `JSONB` | NOT NULL |

Indexes:
- `ix_evidence_items_incident_collected (incident_id, collected_at)`
- `ix_evidence_items_run_id (run_id)`
- `ix_evidence_items_type (evidence_type)`

**Note on existing tables:**
- No schema changes required to `incidents`, `event_records`, `audit_events`, `outbox_messages`, or `local_queue_messages`.
- Existing `audit_events` rows will be written with `actor="evidence-collector"`, `action="evidence.collection_started" | "evidence.collection_completed" | "evidence.collection_partial" | "evidence.collection_failed"`, `correlation_id=str(run_id)`, and `payload_hash` summarizing the run digest.
- Large payloads exceeding the future PostgreSQL threshold can add an optional nullable `object_ref` column in a later migration — **do not add S3/object storage prematurely**.

---

## 7. API Changes (Optional for MVP)

Phase 3 collection runs asynchronously via the worker; the ingestion endpoint `POST /api/v1/events/cloudwatch` remains **unchanged** (no breaking contract changes).

For inspection/debugging (and future operator console readiness), optional read-only endpoints can be added as a final MVP step:

- `GET /api/v1/incidents/{incident_id}` — returns incident metadata, `status`, `version`, and latest collection run summary.
- `GET /api/v1/incidents/{incident_id}/evidence` — returns paginated `evidence_items` ordered by `collected_at`, with bounded `limit` (default `50`, max `200`).
- `GET /health` — calls `check_database_health()` (already implemented in `session.py`).

All read endpoints remain unauthenticated only in local dev; authentication/RBAC is a hard prerequisite before any non-local exposure.

---

## 8. Worker Integration & Collection Reliability

### Transaction Boundaries (Preserving Phase 2 Discipline)

External cloud API calls **must never execute while holding a PostgreSQL row lock**.

1. **DB Transaction 1 (short):** Load `EventRecord` + `Incident` by `dedupe_key`. If an `evidence_collection_runs` row for that `idempotency_key` is already `complete`, return immediately (idempotent no-op) and acknowledge the queue message. Otherwise create/claim the run (`status="collecting"`, `attempts += 1`, `started_at=func.now()`) and update `Incident.status = "collecting_evidence"` (only if still `"received"` or `"evidence_failed"`). Commit immediately.
2. **External Collection (no DB transaction held):** Execute selected collectors with per-collector timeout and overall run deadline (`concurrent.futures.ThreadPoolExecutor` or bounded sequential execution with botocore `connect_timeout` / `read_timeout` and `retries={"max_attempts": 1}` so SentinelOps owns retry semantics).
   - Collector #1 (`alarm_metadata`) runs first so its validated metric definition can feed collector #2 (`metric_observations`). If collector #1 fails, collector #2 is skipped and recorded explicitly as `failed`/`skipped_dependency` — never silently omitted.
   - Collector #3 (`alarm_history`) runs independently so a failure in #1/#2 still allows partial evidence collection.
3. **DB Transaction 2 (short):**
   - Upsert each collector's `EvidenceItem` idempotently (`ON CONFLICT (dedupe_key) DO UPDATE` only when upgrading a previous non-`collected` failure to `collected`, never overwriting valid collected evidence with a later transient failure).
   - Compute aggregate run status:
     - All collectors `collected`/`empty` → `complete` (Incident → `evidence_ready`, `EventRecord.processing_status` → `processed`).
     - Some succeeded, at least one failed/timed out → `partial`:
       - If any failure is **retryable** and `message.attempts < max_attempts` → persist partial items, keep `EventRecord.processing_status = "accepted"`, raise `RetryableCollectionError` so `EventWorker` calls `queue.retry()`. Already-collected items are skipped on retry!
       - If all failures are permanent or `message.attempts >= max_attempts` → run `partial`, Incident → `evidence_partial` (never `evidence_ready` / `investigated`!), `EventRecord.processing_status` → `evidence_partial`, acknowledge message (do not infinite-loop).
     - All collectors failed/timed out:
       - If retryable and attempts remain → run `failed`, keep `EventRecord` retryable, raise `RetryableCollectionError`.
       - If permanent or attempts exhausted → run `failed`, Incident → `evidence_failed`, `EventRecord.processing_status` → `evidence_failed`, dead-letter or acknowledge per policy.
     - Zero matching collectors → run `unsupported`, Incident → `evidence_unsupported`, `EventRecord.processing_status` → `unsupported`.
   - Append corresponding `AuditEvent` row in the same transaction.
4. **Acknowledge outside TX:** `EventWorker` calls `queue.acknowledge(message)` / `retry()` / `dead_letter()` with existing Phase 2 `LeaseLostError` protection intact.

### Failure Matrix

| Failure Type | Examples | Handling |
|---|---|---|
| Retryable | AWS throttling (`Throttling`, `RequestLimitExceeded`), HTTP 5xx, network timeout, read timeout | Persist partial results, record `error_code`, retry via existing queue backoff up to `max_attempts`. |
| Permanent | `AccessDenied`, `ValidationException`, `ResourceNotFound` (missing alarm), malformed ARN | Record `failed` item + sanitized `error_code`, do **not** retry infinitely. |
| Timeout | Exceeds per-collector or total run deadline | Record `status="timeout"`, `error_code="TIMEOUT"`, treat as retryable until `max_attempts`. |
| Worker crash mid-collection | `SIGKILL` / `SystemExit` between TX 1 and TX 2 | Queue lease expires; next worker reclaims message and re-runs using the same `idempotency_key` (`ON CONFLICT` prevents duplicates). |
| Lost queue lease | Slow collection exceeds `lease_seconds` | Existing `LeaseLostError` prevents stale ack/retry/DLQ. Recommendation: ensure `lease_seconds >= max_total_collection_timeout + 15s`. |
| Duplicate queue delivery | At-least-once redelivery after TX 2 commit but before ack | TX 1 sees `run.status == "complete"` → no-op, skips AWS calls, acks message. |

### Backward Compatibility

Make the collector optional in `EventWorker.__init__(..., evidence_service=None)` so existing Phase 2 tests calling `EventWorker(sessions, queue)` continue to work unchanged without altering Phase 2 semantics.

---

## 9. Security Considerations

1. **Strictly read-only IAM policy:** Future AWS role permits only `cloudwatch:DescribeAlarms`, `cloudwatch:GetMetricData`, and `cloudwatch:DescribeAlarmHistory` (scoped to configured account/region). Zero write/mutate/remediation permissions.
2. **No hardcoded credentials:** AWS access uses standard SDK credential chain / workload identity / IAM role only.
3. **No secrets in logs or evidence:** Sanitizer strips known secret/token patterns and never logs raw SDK request headers, auth tokens, or full response bodies. Error messages are mapped to safe codes and truncated to `1024` chars.
4. **Untrusted input boundary:** Treat alarm names, state reasons, alarm descriptions, and history summaries strictly as untrusted data:
   - Never pass collected text into shell commands, `eval`, SQL formatting, or dynamic collector/API selection.
   - Validate ARNs, account ID (12 digits), and region allowlists before calling any AWS API.
   - Strip null bytes / unsafe control characters from strings.
5. **Bounded resource usage:** Enforce `timeout_seconds` (per collector & total), `max_items`, `max_string_length`, and `max_payload_bytes` (default `64 KiB` serialized JSON) so a noisy alarm or oversized response cannot exhaust worker memory or PostgreSQL storage.
6. **External validation:** Validate AWS API responses into typed Pydantic models (`extra="ignore"` or explicit field extraction) rather than dumping raw boto3 dicts into JSONB.
7. **Deterministic provenance:** Record `account_id`, `region`, `api_operation`, `collector_id`, `collector_version`, `request_id`, and `payload_hash` for downstream auditability.
8. **Disabled by default in local mode:** Introduce `SENTINELOPS_EVIDENCE_BACKEND=disabled|aws` (default `disabled` or injected stub in tests) so local dev never attempts unintended AWS network calls.

---

## 10. Implementation Sequence (Recommended)

Implement in small, independently reviewable PRs/commits:

1. **Step 3.1 — Contracts, settings, sanitizer, and registry** (pure Python, zero DB/AWS).
   - Add `contracts.py`, `settings.py`, `sanitizer.py`, `registry.py`.
   - Unit tests for validation, truncation, hashing, allowlist, duplicate registration, and unsupported resources.
2. **Step 3.2 — Database schema & repository** (migration `0004_evidence_collection`).
   - Add `EvidenceCollectionRun` and `EvidenceItem` models in `models.py`.
   - Create Alembic migration `0004_evidence_collection` (test upgrade/downgrade strictly on `sentinelops_test`).
   - Add `EvidenceRepository` with idempotent run/item persistence and `AuditEvent` writes.
3. **Step 3.3 — Read-only CloudWatch collectors** (lazy `boto3` + injected fake clients).
   - Implement `cloudwatch_alarm.py` (metadata, metrics, history).
   - Deterministic unit tests using fake CloudWatch clients covering success, empty, throttling, access denied, malformed responses, and truncation.
4. **Step 3.4 — Collection service & worker integration**.
   - Implement `EvidenceCollectionService` with short DB transactions and bounded execution.
   - Integrate optionally into `EventWorker` (`evidence_service=None` default for backwards compatibility) and `worker.py::main()` behind `SENTINELOPS_EVIDENCE_BACKEND`.
   - Ensure `lease_seconds` validation warns/fails if shorter than total collection timeout.
5. **Step 3.5 — Read-only inspection API & docs** (optional MVP polish).
   - Add `GET /api/v1/incidents/{id}`, `GET /api/v1/incidents/{id}/evidence`, and `GET /health`.
   - Update `README.md`, `PERSISTENCE_DESIGN.md`, and `QUEUE_DESIGN.md`.
6. **Step 3.6 — Full verification**.
   - Run full SentinelOps test suite twice against `sentinelops_test`, compile check, and Alembic verification.

---

## 11. Testing Strategy

All tests must be deterministic and run locally without live AWS credentials:

| Test File | Coverage |
|---|---|
| `test_evidence_contracts.py` | Valid/invalid `NormalizedEvidenceItem`, aware timestamps, account ID validation, payload hash determinism, sanitizer truncation, byte-limit enforcement, control-char stripping, secret redaction patterns. |
| `test_evidence_registry.py` | Collector registration, duplicate ID rejection, deterministic selection order, `SENTINELOPS_ENABLED_COLLECTORS` filtering, unsupported source/resource handling. |
| `test_evidence_collectors.py` | Fake CloudWatch client tests for alarm metadata, metric observations, alarm history; empty responses; throttling (retryable); access denied / not found (permanent); timeout; malformed API responses; oversized payload truncation; alarm-name/ARN validation (rejecting cross-account mismatch). |
| `test_evidence_persistence.py` (PostgreSQL `sentinelops_test`) | Migration `0004` constraints & FK cascades; idempotent run/item upsert (duplicate delivery does not duplicate rows); valid collected item never overwritten by transient retry failure; `AuditEvent` persistence; partial failure keeps incident in `evidence_partial` (never `evidence_ready`); complete failure marks `evidence_failed`; transaction rollback integrity; DB clock `func.now()` consistency. |
| Worker + end-to-end integration | Full flow: CloudWatch event → API → DB → outbox → dispatcher → local queue → `EventWorker` + stubbed `EvidenceCollectionService` → `EvidenceCollectionRun` + `EvidenceItem` + `AuditEvent` + `Incident.status="evidence_ready"`. Also cover retry on transient collector error, partial success across retries (skipping already-collected items), permanent failure without infinite retry, worker crash recovery, and lost-lease safety. |
| Security & boundary checks | Untrusted strings containing shell/SQL/prompt-injection text stored verbatim as data without executing anything; no credential strings in logs or error summaries; cross-account ARN rejected; `boto3` never imported when `backend="disabled"` or client injected. |

---

## 12. Risks & Trade-offs

| Risk / Trade-off | Impact | Mitigation |
|---|---|---|
| **Lease expiry during slow collection** | Stale worker loses lease and another worker starts duplicate read-only API calls. | Enforce `lease_seconds >= max_total_collection_timeout + 15s` in settings validation; collectors are read-only and DB writes are idempotent. |
| **PostgreSQL JSONB payload growth** | Large evidence sets increase DB size and backup times. | Enforce `64 KiB` default cap per item and bounded lookback/datapoint limits; defer S3/object storage until actual payload sizes justify it. |
| **Missing `detail.configuration` in event payload** | Requires an extra `DescribeAlarms` API call before querying metrics. | Accepted trade-off for MVP: `DescribeAlarms` is low-cost, authoritative, and avoids stale event configs. |
| **No live AWS verification in CI** | Real boto3 response quirks, IAM policy gaps, or throttling formats could differ from fakes. | Validate contracts against documented AWS SDK response shapes; plan an optional read-only sandbox AWS smoke test after MVP completion. |
| **In-memory `collector` chaining (#1 → #2)** | Collector #2 depends on #1's discovered metric descriptor. | Explicit dependency check; if #1 fails, #2 records a clear dependency failure instead of silently disappearing. |
| **Existing `EventRecord.processing_status` overloading** | Previously binary (`accepted` → `processed`). | Use explicit statuses (`accepted`, `processed`, `evidence_partial`, `evidence_failed`, `unsupported`) or track collection granularity on `evidence_collection_runs.status` and `incidents.status` while keeping `EventRecord` aligned. |
| **No authentication on read API** | If added and exposed publicly, incident/evidence data would leak. | Keep strictly local-only until authentication/RBAC is added in a dedicated security milestone. |
| **Scope creep into AI/remediation** | Delays core reliability and mixes untrusted read data with write paths. | Hard boundary: Phase 3 is strictly read-only evidence collection and storage; AI and remediation stay in later phases. |
