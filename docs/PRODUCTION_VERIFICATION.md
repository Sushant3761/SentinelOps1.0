# SentinelOps1.0 — Production Verification Report

- **Project:** SentinelOps1.0
- **Production API:** https://sentinelops1-api.onrender.com
- **Audit Date:** 27 December 2026
- **Environment:** Render (Docker + FastAPI + PostgreSQL)
- **Verification Mode:** Read-only production verification and zero-write HTTPS testing

---

## 1. Executive Summary

SentinelOps1.0 has passed its deployment health, database readiness, authentication, authorization, security-header, and pagination-validation checks for the deployed API layer.

The production API is accessible over HTTPS, connects successfully to PostgreSQL, and enforces separate ingestion and read API-key scopes.

All five read endpoints returned their expected `404` responses when queried with a valid read key and a valid, nonexistent UUID. All tested pagination-boundary and invalid-payload checks returned `422`.

**Overall result: Core zero-write production API verification passed, with invalid-UUID output confirmation, old-key invalidation confirmation, real-event ingestion, and background-processing verification still pending.**

This report does not constitute complete end-to-end production readiness.

## 2. Deployment Verification

| Component | Status | Evidence / Source | Observation |
|---|---|---|---|
| Render Web Service | PASS | Live probe | Service responds over HTTPS (`Server: cloudflare`, `x-render-origin-server: uvicorn`) |
| Docker deployment | PASS | Live probe | Container starts and serves requests |
| FastAPI / Uvicorn | PASS | Live probe | API responds to HTTPS requests |
| PostgreSQL connection | PASS | Live probe | `/health/ready` returned `{"status":"ok","database":"ok"}` |
| HTTPS | PASS | Live probe | Production endpoint accessible with HSTS enabled |
| Database migrations | PASS | Deployment record | Alembic migration `0005_investigation (head)` applied (not directly queryable via HTTP) |
| Production API documentation | PASS | Live probe | `/docs`, `/redoc`, and `/openapi.json` returned `404` |

### Health endpoints

| Endpoint | Expected | Observed | Verification Source |
|---|---|---|---|
| `GET /health/live` | 200 | 200 | Independent live probe (`{"status":"alive"}`) |
| `GET /health/ready` | 200 | 200 | Independent live probe (`{"status":"ok","database":"ok"}`) |
| `GET /health` | 200 | 200 | Operator-reported (shares the readiness handler in code) |

Production documentation endpoints (`/docs`, `/redoc`, and `/openapi.json`) correctly return `404`.

## 3. Authentication and Authorization

The API enforces separate credentials for ingestion (`SENTINELOPS_INGEST_API_KEY`) and read (`SENTINELOPS_READ_API_KEY`) operations.

| Test | Expected | Result | Verification Source |
|---|---|---|---|
| Missing API key | 401 | PASS | Independent live probe |
| Invalid API key (`X-API-Key`) | 401 | PASS | Independent live probe |
| Dummy API key through query parameter | 401 | PASS | Independent live probe |
| Real API key through query parameter | 401 | PASS | Operator-reported |
| Malformed `Authorization` header (`Basic`) | 401 | PASS | Independent live probe |
| Conflicting `X-API-Key` and `Authorization: Bearer` headers | 401 | PASS | Independent live probe |
| Ingest key on read endpoint | 403 | PASS | Operator-reported |
| Read key on ingest endpoint | 403 | PASS | Operator-reported |
| Replacement read key via `X-API-Key` | 404 for nonexistent incident | PASS | Operator-reported |
| Replacement read key via `Bearer` authentication | 404 for nonexistent incident | PASS | Operator-reported |
| Old (rotated) read key returns `401` | 401 | **UNCONFIRMED** | No captured verification output available |

The `404` responses from authenticated requests confirm that authentication succeeded and the API proceeded to resource lookup.

**Rotated READ API key status:** The previously exposed read key was rotated in Render and the replacement read key was verified to work against production (`404` on a nonexistent UUID, `403` on ingestion). Independent confirmation that the old key now returns HTTP `401` is **unconfirmed** — no verification output for the old key is recorded in this repository or audit session, and neither the old nor current key was retrieved, printed, exposed, or requested.

## 4. Read Endpoint Verification

All five read endpoints were tested using a valid read key and a valid, nonexistent UUID (`00000000-0000-0000-0000-000000000000`).

| Endpoint | Expected | Observed | Verification Source |
|---|---|---|---|
| `GET /api/v1/incidents/{incident_id}` | 404 | 404 | Operator-reported |
| `GET /api/v1/incidents/{incident_id}/evidence` | 404 | 404 | Operator-reported |
| `GET /api/v1/incidents/{incident_id}/investigations` | 404 | 404 | Operator-reported |
| `GET /api/v1/incidents/{incident_id}/investigation` | 404 | 404 | Operator-reported |
| `GET /api/v1/investigations/{run_id}` | 404 | 404 | Operator-reported |

All five returned the expected resource-not-found (`404`) responses. Response bodies for existing production records (`200`) have not been verified because no production incident was created.

## 5. Input and Pagination Validation

The following validation checks were recorded against production on 27 December 2026:

| Test | Invalid Input | Expected | Observed | Status |
|---|---|---|---|---|
| Invalid UUID | `not-a-uuid` | 422 | *(no captured output in session)* | **UNCONFIRMED** |
| Evidence minimum limit | `limit=0` | 422 | 422 | PASS *(operator-reported)* |
| Evidence maximum limit | `limit=201` | 422 | 422 | PASS *(operator-reported)* |
| Negative offset | `offset=-1` | 422 | 422 | PASS *(operator-reported)* |
| Investigation maximum limit | `limit=101` | 422 | 422 | PASS *(operator-reported)* |
| Invalid ingestion payload | `{}` | 422 | 422 | PASS *(operator-reported)* |

Configured pagination boundaries in `sentinelops/ingestion/api.py`:

- Evidence `limit`: `1–200` (default `50`)
- Investigation `limit`: `1–100` (default `20`)
- `offset`: `0` or greater (default `0`)

The invalid UUID check (`GET /api/v1/incidents/not-a-uuid` with a valid read key) is marked **UNCONFIRMED** because no raw PowerShell output confirming HTTP `422` was captured in this audit session.

## 6. Security Header Verification

Production responses were independently inspected during live zero-write HTTPS probes (`200` on `/health/live` and `/health/ready`; `401` on `/api/v1/incidents/00000000-0000-0000-0000-000000000000`):

| Header | Observed Value | Status |
|---|---|---|
| `Strict-Transport-Security` | `max-age=31536000; includeSubDomains` | PASS |
| `X-Content-Type-Options` | `nosniff` | PASS |
| `X-Frame-Options` | `DENY` | PASS |
| `Content-Security-Policy` | `default-src 'none'; frame-ancestors 'none'` *(on `/api/v1/*`)* | PASS |
| `Referrer-Policy` | `no-referrer` | PASS |
| `Permissions-Policy` | `geolocation=(), microphone=(), camera=()` | PASS |
| `Cache-Control` | `no-store` *(on `/api/v1/*`)* | PASS |
| `WWW-Authenticate` | `Bearer` *(on `401` auth failures)* | PASS |
| `X-RateLimit-Limit` | `120` *(on `/api/v1/*` read scope)* | PASS |
| `X-RateLimit-Remaining` | Decremented across requests *(see observation below)* | PASS |

### Proxy and rate-limiting observation

- **Live observation:** During live testing, rate-limit observations showed requests arriving through at least two Render internal proxy peer IPs while `SENTINELOPS_TRUST_PROXY_HEADERS=false`. This suggests unauthenticated IP-based rate-limit buckets may vary by proxy peer. Authenticated rate limiting uses API-key isolation. The exact proxy behavior has not been independently established.
- **Confirmed implementation behavior:** In `sentinelops/ingestion/security.py`, `SENTINELOPS_TRUST_PROXY_HEADERS` defaults to `false`, so `X-Forwarded-For` is ignored and unauthenticated callers are keyed by `scope["client"][0]` (the connecting peer IP), while valid authenticated callers are keyed by constant scope labels (`key:ingest` / `key:read`). The rate limiter is strictly **per process** (in-memory, non-distributed) and resets on restart.

No deliberate `429` rate-limit exhaustion was performed against production.

## 7. Production Data Integrity

The verification used nonexistent UUIDs and invalid request payloads only.

**No valid production event was submitted.**

Therefore:

- No production incident was intentionally created.
- No evidence collection run was triggered.
- No investigation run was created.
- No production database records were intentionally modified by these tests.

Ingestion persistence, normalization, and deduplication mechanisms have been verified through code review and local tests (including PostgreSQL integration tests prior to deployment), not through a live production ingestion.

## 8. Background Processing Status

The current Render free-tier deployment contains only:

- FastAPI Web Service
- PostgreSQL Database

The following background services are **not deployed**:

- Outbox Dispatcher (`sentinelops.queue.dispatcher_cli`)
- Event Worker (`sentinelops.worker`)

Consequently, the production environment does not currently provide active asynchronous event processing.

The evidence (`SENTINELOPS_EVIDENCE_BACKEND=disabled`) and investigation (`SENTINELOPS_INVESTIGATION_BACKEND=disabled`) backends are also disabled.

This deployment therefore demonstrates the API and database layer, not the complete automated incident-processing pipeline.

## 9. Remaining Verification Items

| Item | Status |
|---|---|
| Health and readiness endpoints (`/health/live`, `/health/ready`, `/health`) | Verified *(live probe for live/ready; operator-reported for `/health`)* |
| Production documentation disabled (`/docs`, `/redoc`, `/openapi.json`) | Verified |
| Read endpoint `404` behavior (all five endpoints) | Verified *(operator-reported)* |
| Pagination validation (`limit=0`, `limit=201`, `offset=-1`, `limit=101`) | Verified *(operator-reported)* |
| Query-parameter API-key rejection (`401`) | Verified *(live probe with dummy key; operator-reported with real key)* |
| Security and rate-limit response headers | Verified *(live probe)* |
| Invalid UUID validation (`not-a-uuid` → `422`) | **Unconfirmed** *(no captured PowerShell output in session)* |
| Old (rotated) READ API key invalidation (`401`) | **Unconfirmed** *(rotation completed; old-key `401` not independently confirmed)* |
| Real event ingestion (`POST /api/v1/events/cloudwatch`) | Not performed |
| Live production idempotency verification | Not performed |
| Real incident response schema (`200`) | Not verified against a production record |
| Dispatcher and worker processing | Not deployed |
| Evidence collection (`aws` backend) | Disabled |
| Investigation generation (`fake` backend; no real LLM integration exists) | Disabled |
| Production `429` rate-limit exhaustion behavior | Not deliberately triggered |
| Exact Render proxy peer / `X-Forwarded-For` behavior | Not independently established |

These are known verification gaps and deployment limitations, not confirmed runtime failures.

## 10. Important Operational Considerations

1. The Render PostgreSQL free-tier expiration is expected on **26 January 2027**. Plan a backup (`pg_dump`) and migration before that date.
2. The API may sleep when idle under the free-tier configuration; the first request after idle periods may experience cold-start latency.
3. Keep ingestion and read credentials separate, and confirm old rotated keys return `401` after any rotation.
4. Never commit production credentials to GitHub or expose them in chat, logs, or docs.
5. Do not describe background processing as operational until the dispatcher and worker services are deployed and verified.
6. Do not claim live AWS CloudWatch integration or automated AI/LLM investigation without successful end-to-end testing (note that only `disabled` and `fake` investigation backends exist in this repository).
7. Do not enable `SENTINELOPS_TRUST_PROXY_HEADERS=true` until Render's exact `X-Forwarded-For` behavior is verified.

## 11. Final Assessment

| Area | Assessment |
|---|---|
| Deployment | PASS |
| API availability | PASS |
| Database readiness | PASS |
| Authentication | PASS *(old READ-key `401` invalidation unconfirmed)* |
| Authorization | PASS |
| Security headers | PASS |
| Pagination validation | PASS |
| Invalid UUID validation | UNCONFIRMED *(missing captured output)* |
| Read endpoint routing (`404` checks) | PASS |
| Live ingestion | NOT VERIFIED |
| Live idempotency | NOT VERIFIED |
| Real incident response schema | NOT VERIFIED |
| Background processing | NOT DEPLOYED |
| Evidence collection | DISABLED |
| Investigation generation | DISABLED |
| Deliberate `429` rate-limit test | NOT PERFORMED |

### Final Verdict

**SentinelOps1.0 has passed its current zero-write production API verification for the tested controls, with two minor confirmation gaps remaining (`not-a-uuid` HTTP `422` captured output and independent `401` confirmation for the rotated READ key).**

The deployment is operational at the API and database layer, and the live-tested security and routing controls behaved as expected. Complete end-to-end event processing is **not** production-verified because the dispatcher and worker are not deployed, evidence and investigation backends are disabled, and no valid production ingestion has been executed.

**Recommended next milestone:** Capture confirmation output for the invalid-UUID check and old-key invalidation, plan PostgreSQL continuity ahead of 26 January 2027, and perform a single controlled synthetic ingestion/idempotency test only with explicit approval.
