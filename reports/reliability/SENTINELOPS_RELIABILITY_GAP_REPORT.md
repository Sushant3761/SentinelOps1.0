# SentinelOps1.0 — Full Backend Reliability Gap Report

- **Audit Date:** 28 December 2026
- **Repository:** `Sushant3761/SentinelOps1.0` (`origin/main` commit `1209324`, merged PR #8)
- **Production URL:** `https://sentinelops1-api.onrender.com`
- **Budget:** ₹0/month
- **Mode:** Strictly read-only review of code, CI workflow, Docker Compose, and production verification docs.

---

## 1. Executive Summary

SentinelOps1.0 exhibits **strong core engineering discipline**: transactional outbox atomicity, `FOR UPDATE SKIP LOCKED` lease claiming with PostgreSQL `func.now()`, idempotency constraints across every pipeline stage, two-short-transaction separation around external I/O, fail-closed production security config, route-aware CSP, constant-time API-key auth, and isolated zero-DB Demo Mode.

However, there is a sharp distinction between **what is implemented & tested locally/CI** versus **what is actually active in production** on Render Free (₹0/month). No disabled feature is treated as operational below.

---

## 2. Capability Matrix: Implemented vs. CI vs. Production

| Capability | Implemented Locally | Tested in CI (`postgres:16.9`) | Configured in Production | Actually Enabled in Production |
|---|---|---|---|---|
| **Web UI (`/`–`/ingest`) + P1 Static Caching** | Yes | Yes (unit/TestClient) | Yes | **Yes** (live-verified `9/9` assets) |
| **Isolated Demo Mode (`/api/demo/*`)** | Yes | Yes | Yes | **Yes** (in-memory, zero DB) |
| **Public Capabilities (`/api/system/capabilities`)** | Yes | Yes | Yes | **Yes** (live-verified) |
| **CloudWatch Ingestion (`POST /api/v1/events/cloudwatch`)** | Yes | Yes (PG integration) | Yes | **Yes** *(no real prod event ingested yet)* |
| **Incident Read/List/Dashboard APIs (incl. P2/P3)** | Yes | Yes (PG integration) | Yes *(deploy PR #8 unverified live)* | **Yes** *(auth `401` verified; positive `200` not run on empty DB)* |
| **Health & Readiness (`/health/live`, `/health/ready`, `/health`)** | Yes | Yes | Yes | **Yes** (live-verified) |
| **Scoped API-Key Auth, Body Limits, Security Headers, HSTS** | Yes | Yes | Yes | **Yes** *(old rotated READ key `401` still unconfirmed)* |
| **Per-Process Rate Limiting (`InProcessRateLimiter`)** | Yes | Yes | Yes | **Yes** *(resets on sleep/restart; per-process only)* |
| **PostgreSQL 16.16 Persistence & Migrations (`0005_investigation`)** | Yes | Yes (`upgrade`/`downgrade`) | Yes | **Yes — EXPIRES 26 Jan 2027** |
| **Transactional Outbox + `OutboxDispatcher`** | Yes | Yes (PG integration) | **No** (no worker service) | **No** (`background_processing_enabled=false`) |
| **Durable `PostgresQueue` + `EventWorker`** | Yes | Yes (PG integration) | **No** (no worker service) | **No** |
| **AWS SQS Queue Adapter (`SQSQueue`)** | Yes | Mocked unit tests only | **No** | **No** |
| **CloudWatch Read-Only Evidence Collectors (`boto3`)** | Yes | Mocked unit tests only | `disabled` | **No** (`SENTINELOPS_EVIDENCE_BACKEND=disabled`) |
| **Grounded Investigation Engine (`DeterministicFakeGateway`)** | Yes | Mocked + PG tests (`fake`) | `disabled` | **No** (`SENTINELOPS_INVESTIGATION_BACKEND=disabled`) |
| **Real LLM Provider Integration** | **No** | No | No | **No** (only `disabled`/`fake` exist) |
| **Manual Investigation Trigger / Approval / Remediation** | **No** | No | No | **No** |
| **Always-Warm 24/7 Compute** | N/A | N/A | Render Free | **No** (sleeps after 15 min idle) |

---

## 3. Subsystem-by-Subsystem Reliability Review

| Subsystem | Strengths (Verified) | Gaps / Risks (Verified) | Severity |
|---|---|---|---|
| **Queue & Outbox** (`queue/dispatcher.py`, `queue/postgres.py`) | Atomic TX commit with incident; `SKIP LOCKED`; PG `func.now()` clock; `lease_owner` + `lease_token` fencing; exponential backoff; `uq_local_queue_outbox_id` idempotency | 1) Not deployed on Render Free.<br>2) `exhausted_ids` `UPDATE ... WHERE id IN (SELECT ... SKIP LOCKED)` runs unbounded without `LIMIT` on every poll.<br>3) `SQSQueue.dead_letter()` does `send_message(dlq)` then `acknowledge()` — duplicate DLQ entry possible if ack fails.<br>4) No stale-lease reaper metrics/alerts. | **Medium** *(inactive in prod)* |
| **Dispatcher & Worker Crash Recovery** (`dispatcher_cli.py`, `worker.py`) | Both handle `SIGINT`/`SIGTERM`, set `stop_event`, call `engine.dispose()`. `LeaseLostError` handled safely on ack/retry/dead-letter. | **Intentional fail-fast:** `run_dispatcher_loop()` only catches `OutboxPublishError` (tested in `test_reliability_units.py:126-134`), and `EventWorker.run()` has no `try/except` around `process_one()`. Any transient DB `OperationalError` (e.g., Neon wake blip) terminates the process, relying on container supervisor restarts. | **Medium** *(if workers enabled)* |
| **Retry Policies & Idempotency** | SHA-256 `dedupe_key` on `incidents`, `event_records`, `outbox_messages`; `idempotency_key` on `evidence_collection_runs`, `investigation_runs`; `upsert_item()` never overwrites `collected`/`empty` with failure. | When `evidence_service is None` and `investigation_service is not None` (`worker.py:45-74`), `EventRecord.processing_status` is marked `"processed"` *before* investigation finishes — retry leaves `event_records` saying `"processed"` while investigation is retrying. | **Low** |
| **Transaction Safety** | Zero DB locks held across external AWS/model calls; atomic commits for evidence finalization and investigation reports + normalized findings + `AuditEvent`. | No `statement_timeout` configured in production; `connect_args["options"]` breaks PgBouncer transaction poolers if set. | **Medium** *(DB continuity)* |
| **Evidence Collection** (`evidence/service.py`) | Per-collector timeout, total deadline, payload sanitization, `alarm_metadata` shared-data caching, `ThreadPoolExecutor` isolation. | `_run_with_timeout()` (`evidence/service.py:45-64`) spawns a new `ThreadPoolExecutor(max_workers=1)` per call; `shutdown(wait=False)` cannot forcibly kill a blocked `boto3` thread — repeated timeouts can leak threads/memory on 512 MB RAM containers. | **Medium** *(disabled in prod)* |
| **Investigation Processing** (`investigation/service.py`, `repository.py`) | Lease-guarded report completion, strict JSON/grounding validation, bounded `max_validation_retries`, `CheckConstraint` invariants in PostgreSQL. | Only `DeterministicFakeGateway` exists (no real LLM adapter). No manual re-trigger endpoint (`POST /api/v1/incidents/{id}/investigations`). | **Low** *(honestly documented)* |
| **API Error Handling** (`ingestion/api.py`) | Clean `422` validation, `404` missing resources, `503` masked DB errors (no leaked SQL/credentials — tested). | No structured error envelope standardization across `RequestBodyLimitMiddleware` vs FastAPI `HTTPException`? Actually both use `{"detail": {"message": ...}}` — good! No global unhandled-exception handler for unexpected non-route errors ensuring JSON + request ID. | **Low** |
| **Authentication & Authorization** (`ingestion/security.py`, `config/settings.py`) | Fail-closed prod config (`>=32`-char distinct keys), constant-time UTF-8 `hmac.compare_digest`, rejects query-param/duplicate/conflicting/non-ASCII headers, centrally protected `ingest_router` / `read_router`. | **Pending confirmation:** Old (rotated) READ API key returning `401` and `not-a-uuid` → `422` captured output remain unconfirmed in `docs/PRODUCTION_VERIFICATION.md`. No key-rotation overlap window (single key per scope). | **Medium** *(operational hygiene)* |
| **Rate Limiting** (`ingestion/security.py`) | Bounded `OrderedDict` LRU (`max_buckets=10000`), HMAC-SHA256 bucket fingerprinting (raw keys never stored), separate scopes (`ingest`, `read`, `demo_ingest`, `demo_read`). | Strictly **per-process in-memory**: resets on Render spin-down/restart and multiplies across replicas. `SENTINELOPS_TRUST_PROXY_HEADERS=false` caused Render internal proxy peer IPs to split unauthenticated IP buckets (observed live in `PRODUCTION_VERIFICATION.md:121`). | **Low–Med** *(acceptable for ₹0/mo)* |
| **Logging & Monitoring** (`main.py`, `worker.py`, `dispatcher_cli.py`) | `worker.py` and `dispatcher_cli.py` configure `logging.basicConfig(level=LOG_LEVEL, format=...)`. Structured `extra={...}` fields used on key events. | 1) **`sentinelops/main.py` does NOT configure logging (`logging.basicConfig`)** — `sentinelops.ingestion` `INFO`/`WARNING` logs are dropped under default Uvicorn logging.<br>2) **No HTTP `request_id` / correlation ID middleware** or access-log propagation.<br>3) **No metrics endpoint (`/metrics`), tracing, or external uptime/expiry alerting.**<br>4) Log output is plain text, not JSON structured logs. | **Medium** |
| **Startup & Shutdown** (`main.py`, `worker.py`, `dispatcher_cli.py`) | Lazy engine creation, `lifespan` `engine.dispose()`, `SIGINT`/`SIGTERM` handlers in worker and dispatcher. | No graceful draining flag in `/health/ready` during container termination. `app = build_app()` executes at import time (fine for Render, note for tests). | **Low** |
| **Production Verification Gaps** (`docs/PRODUCTION_VERIFICATION.md`) | Thorough zero-write HTTPS verification completed on 27 Dec 2026 + P1 verified on 28 Dec 2026. | 1) Live PR #8 (P3) deployment not yet re-verified on Render.<br>2) No single controlled synthetic ingestion/idempotency test executed in prod.<br>3) `BACKUP_VERIFICATION_REPORT.md` has not verified source-to-restore row-count equality or non-empty-data recovery. | **Medium** |

---

## 4. Discrepancies Between Docs & Code / Live State

1. **`docs/PRODUCTION_VERIFICATION.md` (dated 27 Dec 2026):** Still reflects pre-UI / pre-P1 / pre-P2 / pre-P3 state (PR #3+ UI and P1–P3 are now merged; `P1_PRODUCTION_VERIFICATION.md` is untracked locally).
2. **`sentinelops/incidents/service.py:1`:** Stale module docstring says `"""Incident creation port; persistence is deliberately not implemented yet."""` even though `PersistentIncidentService` is implemented right below it.
3. **`README.md`:** Accurately states workers/evidence/investigation are disabled on Render Free — **good**, no misleading production claims. However, `README.md:66` says *"backup & isolated restore verified"* without noting row-count equality is unverified, and does not yet mention P1/P2/P3 optimizations.
4. **Unused `AuditEvent` read path & unused `check_database_health` in API:** `audit_events` is written by evidence/investigation repos but has zero API/UI read endpoints.

---

## 5. Summary of Highest-Value Reliability Fixes (₹0/month, Zero Scope Creep)

1. **P0 — Database Continuity:** Migrate Render PostgreSQL Free (expires **26 Jan 2027**) → **Neon Free (PostgreSQL 16)** with fresh pre-cutover backup, row-count verification, and safe pool/timeout env vars.
2. **P1 — Quick Verification Closures:** Confirm old rotated READ key returns `401`, confirm `not-a-uuid` returns `422`, confirm Render region, and record live DB size/row counts (read-only).
3. **P1 — Small Code Reliability Hardening (No Migrations):**
   - Configure `logging.basicConfig` in `sentinelops/main.py` matching `LOG_LEVEL` (parity with `worker.py` / `dispatcher_cli.py`).
   - Add safe request-scoped `X-Request-ID` correlation header / logging middleware.
   - Make `statement_timeout_ms` PgBouncer-safe (warn or avoid startup `options` when pooled; document Neon `-pooler` rule in `.env.example`).
   - Add optional `SENTINELOPS_DB_REQUIRE_SSL` / production `sslmode` guardrail warning.
   - Improve `/health/ready` to avoid duplicating `SELECT 1` unnecessarily and optionally verify `alembic_version` / draining flag.
4. **P2 — P4 Index Hygiene & Performance (Gated on Neon + Local PG `EXPLAIN ANALYZE`):**
   - Drop duplicate `ix_investigation_findings_report_kind`.
   - Add `ix_incidents_opened_at_id` and `ix_evidence_runs_incident_created` after verifying query plans on seeded PG 16.
5. **P3 — Worker Hardening (Only If Workers Are Enabled):**
   - Bounded retry/backoff option for transient DB `OperationalError` in `dispatcher_cli.py` and `worker.py`.
   - Shared bounded `ThreadPoolExecutor` (or proper lifecycle) in `evidence/service.py:_run_with_timeout()`.
   - Add `LIMIT` to `exhausted_ids` sweep in `dispatcher.py` and `postgres.py`.
   - Update stale docstring in `incidents/service.py` and keep `README.md` / `PRODUCTION_VERIFICATION.md` current.
