# SentinelOps

**Cloud incident ingestion, transactional outbox queueing, bounded evidence collection, and grounded investigation — deployed as a single-URL web application.**

![Python](https://img.shields.io/badge/python-3.12%2B-3776ab)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115-009688)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-336791)
![License](https://img.shields.io/badge/license-MIT-blue)

- **Repository:** https://github.com/Sushant3761/SentinelOps1.0
- **Live Production App (Render):** https://sentinelops1-api.onrender.com *(single-URL UI, isolated Demo Mode, and API; free-tier cold start applies)*

SentinelOps turns raw AWS CloudWatch alarm events into durable, deduplicated incidents backed by a PostgreSQL transactional outbox, lease-safe worker queues, bounded read-only evidence collection, and strictly validated investigation reports. A lightweight single-URL web console (`/` · `/dashboard` · `/incidents` · `/incidents/{id}` · `/ingest`) includes an **isolated in-memory Demo Mode** so anyone can explore the platform safely without API keys or database writes.

---

## Live Screenshot (Isolated Demo Mode)

![SentinelOps Operations Dashboard running in isolated Demo Mode on Render](docs/screenshots/dashboard-demo.png)

*Captured from `https://sentinelops1-api.onrender.com/dashboard` — displaying clearly labeled `DEMO DATA` from the bounded in-memory store with zero API keys and zero production PostgreSQL writes.*

---

## Architecture

```mermaid
flowchart LR
  UI["Web UI (/, /dashboard, /incidents, /ingest)"] --> API["FastAPI Single-URL Service"]
  CW["CloudWatch Alarm Event"] --> API
  API --> MW["SecurityHeaders (Route CSP) → CORS → RateLimit → BodyLimit"]
  MW --> DEMO["/api/demo/* (Isolated In-Memory Store)"]
  MW --> AUTH["Scoped API-Key Auth (/api/v1/*)"]
  AUTH --> TX[("PostgreSQL TX")]
  TX --> INC["incidents"]
  TX --> EVT["event_records"]
  TX --> OUT["outbox_messages"]
  OUT --> DISP["OutboxDispatcher (SKIP LOCKED)"]
  DISP -->|postgres| LQ[("local_queue_messages")]
  DISP -->|sqs| SQS["AWS SQS + DLQ"]
  LQ --> WORK["EventWorker (leases & retry)"]
  SQS --> WORK
  WORK --> EV["EvidenceCollectionService (default: disabled)"]
  WORK --> INV["InvestigationService (default: disabled; fake only)"]
```

- **At-least-once delivery:** `POST /api/v1/events/cloudwatch` commits `incidents`, `event_records`, and `outbox_messages` in a single PostgreSQL transaction. `OutboxDispatcher` publishes outside the transaction using lease ownership and `FOR UPDATE SKIP LOCKED`.
- **SHA-256 idempotency:** Deduplication keys (`account:region:source:event_id`) and idempotency keys are enforced by PostgreSQL unique constraints so retries return `duplicate` without extra rows.
- **PostgreSQL clock & lease safety:** `PostgresQueue`, `OutboxDispatcher`, `EvidenceRepository`, and `InvestigationRepository` use PostgreSQL `func.now()` as the single clock to prevent clock skew and stale-worker overwrites.
- **Single-URL web console with isolated Demo Mode:** Zero-build-step HTML, CSS, and vanilla ES modules served directly by FastAPI. Demo Mode (`/api/demo/*`) reuses the real `normalize_cloudwatch_event()` validator and SHA-256 deduplication key against a bounded in-memory store — **zero PostgreSQL access, zero API keys exposed**.
- **Optional Operator Mode (in-memory only):** Users with real `READ` / `INGEST` keys can switch the UI to call live `/api/v1/*` endpoints. Keys are held strictly in tab JS memory (never `localStorage`, cookies, or URLs).

---

## Implemented vs. Planned / Deployment Status

| Component | Status | Notes |
|---|---|---|
| Single-URL Web UI (`/`, `/dashboard`, `/incidents`, `/incidents/{id}`, `/ingest`) | **Deployed & live-verified on Render** | Responsive dark SRE console, strict CSP (`script-src 'self'`), zero inline scripts, zero CDN deps; verified desktop & mobile with 0 console/CSP errors |
| Isolated Demo Mode (`/api/demo/*`) | **Deployed & live-verified on Render** | Labeled simulated incidents (`DEMO DATA`) + live bounded submission/deduplication (`accepted` / `duplicate`); zero DB writes |
| Public non-secret runtime info (`GET /api/system/capabilities`) | **Deployed & live-verified on Render** | Reports allowlisted backend flags honestly without exposing secrets |
| CloudWatch alarm validation & normalization | **Implemented & tested** | Bounded depth/length/collection checks matching DB column widths |
| Authenticated REST API — core baseline (`/api/v1/*`) | **Implemented & live-verified on Render** | `POST /events/cloudwatch`, `GET /incidents/{id}`, `.../evidence`, `.../investigations`, `.../investigation`, `GET /investigations/{run_id}` |
| Authenticated REST API — Phase A/B additions (`/api/v1/*`) | **Deployed (auth-checked live; PG-tested in CI)** | `GET /incidents` (search/filter/sort/paginate), `GET /dashboard/summary`, and enriched `processing` visibility on `GET /incidents/{id}` (unauthenticated requests verified `401` live; positive queries verified in CI PostgreSQL suite) |
| API security hardening | **Deployed & live-verified on Render** | Fail-closed prod config, scoped constant-time UTF-8 `hmac.compare_digest`, duplicate/non-ASCII header `401`, strict ASCII `Content-Length`, body limits, per-process rate limiter, HSTS, route-aware UI/API CSP |
| PostgreSQL persistence & Alembic migrations | **Implemented & live-verified** | Head: `0005_investigation`; isolated PG `16.16` backup & restore verified (`11/11` tables; live source-to-restore row-count equality not yet snapshotted) |
| Performance engineering (P1–P3) | **Merged (`PR #5`, `#6`, `#8`)** | P1 static asset caching live-verified (`9/9`); P2 subresource query reduction & P3 dashboard `UNION ALL` consolidation verified by instrumentation & CI PG tests |
| Transactional outbox, `OutboxDispatcher`, `PostgresQueue`, `EventWorker` | **Implemented & tested** | Active in local Docker Compose; **not deployed as separate workers on Render free tier** |
| AWS SQS & CloudWatch evidence collectors (`boto3`) | **Implemented — mocked tests only** | Default `disabled`; no live AWS verification claimed |
| Grounded investigation engine (`DeterministicFakeGateway`) | **Implemented — mocked tests only** | Default `disabled`; only `disabled` and `fake` backends exist (**no live LLM integration**) |
| Human approval & automated remediation | **Planned (not implemented)** | Design documented in `docs/PROPOSED_ARCHITECTURE.md` |

---

## Key Backend Engineering Features

- **Atomic transactional outbox:** Single PostgreSQL transaction writes `incidents`, `event_records`, and `outbox_messages` together, eliminating dual-write races.
- **Idempotency & race arbitration:** Deterministic SHA-256 deduplication keys and unique constraints across incidents, events, outbox rows, evidence runs/items, and investigation runs.
- **Clock-skew-safe leases:** `OutboxDispatcher`, `PostgresQueue`, `EvidenceRepository`, and `InvestigationRepository` use PostgreSQL `func.now()` and `FOR UPDATE SKIP LOCKED` fencing.
- **Bounded, lock-free external I/O:** Evidence collection and investigation run in two short DB transactions so locks are never held across external calls.
- **Fail-closed security posture:** Distinct `>= 32`-character `INGEST`/`READ` API keys required in production, constant-time UTF-8 `hmac.compare_digest`, strict header/body validation, bounded per-process sliding-window rate limiting, route-aware CSP, and HSTS.
- **Isolated Demo Mode:** Public `/api/demo/*` routes reuse the real `normalize_cloudwatch_event()` validator and SHA-256 deduplication key against a bounded in-memory store (5 seeded records + up to 50 submitted events) with **zero PostgreSQL access and zero secrets exposed**.

---

## Performance Engineering Results (P1–P3)

All optimizations are merged into `main` with zero added infrastructure, zero new dependencies, and zero schema migrations.

| Optimization | PR | Measured Result | Verification Scope |
|---|---|---|---|
| **P1: Static asset caching** (`Cache-Control: public, max-age=300, stale-while-revalidate=3600` on `.css`/`.js`/`.svg`) | #5 | **`9/9` (`100%`)** static assets return cache headers on `GET`/`HEAD`/`304`; repeat browser navigation reuses cached assets (`0` fresh fetches within TTL); APIs retain `no-store` | Live-verified in production browser; Render/Cloudflare edge stayed `DYNAMIC` (no causal `httpx` P50/P95 speedup claimed) |
| **P2: Subresource query reduction** (`incident_exists()` replacing unused `latest_run` lookup) | #6 | **Combined `11 → 8` SQL queries (`27.27%` reduction)**; `3 → 2` (`33.33%`) on `/evidence` and `/investigations`, `5 → 4` (`20.00%`) on `/investigation` | SQLAlchemy `postgresql.dialect()` instrumentation + CI PostgreSQL `before_cursor_execute` assertion |
| **P3: Dashboard query consolidation** (9-branch `UNION ALL` + `include_total=False`) | #8 | **`12 → 2` SQL queries (`83.33%` reduction)**; `incidents` scans `4 → 3`; duplicate `COUNT(incidents.id)` queries `2 → 0` | SQLAlchemy `postgresql.dialect()` instrumentation + CI PostgreSQL `before_cursor_execute` assertion *(production ms latency not claimed)* |

See `reports/performance/` for baselines, raw datasets, and verification notes (`P1_STATIC_ASSET_CACHING_RESULTS.md`, `P2_QUERY_REDUCTION.md`, `P3_DASHBOARD_BASELINE.md`, `P3_DASHBOARD_QUERY_OPTIMIZATION.md`).

---

## API Endpoints

### Public (Unauthenticated)

| Method & Path | Purpose | Notes |
|---|---|---|
| `GET /health/live` | Liveness probe | Exempt from rate limiting |
| `GET /health/ready`, `GET /health` | Database readiness probe (`SELECT 1`) | Returns `200` or `503`; exempt from rate limiting |
| `GET /api/system/capabilities` | Non-secret runtime capability flags | Reports `incident_management_enabled`, `event_ingestion_enabled`, `evidence_collection_enabled`, `investigation_enabled`, `background_processing_enabled`, `demo_mode_enabled`, `auth_enabled`, `rate_limit_enabled`, backend modes; IP rate-limited; never returns keys, URLs, or raw env vars |

### Isolated Demo API (`/api/demo/*` — Unauthenticated, Zero DB Access)

All demo responses carry `"is_demo": true` and `"data_label": "DEMO DATA"`. Demo routes operate strictly on a bounded thread-safe in-memory store (5 deterministic seed incidents + up to 50 newest simulated submissions). They **never** open a PostgreSQL session, modify production records, trigger background jobs, or call AWS/LLM services.

| Method & Path | Purpose |
|---|---|
| `GET /api/demo/summary` | Simulated aggregate counts (incidents, statuses, severities, pipeline, evidence, investigations, recent 5) |
| `GET /api/demo/incidents` | List simulated incidents (`limit`, `offset`, `status`, `severity`, `q`, `sort_by`, `sort_order`) |
| `GET /api/demo/incidents/{incident_id}` | Simulated incident detail with `processing` summary |
| `GET /api/demo/incidents/{incident_id}/evidence` | Simulated evidence items |
| `GET /api/demo/incidents/{incident_id}/investigation` | Latest simulated grounded investigation bundle (`provider_id: "fake"`) |
| `GET /api/demo/incidents/{incident_id}/investigations` | List simulated investigation runs |
| `POST /api/demo/events/cloudwatch` | Validates with real `normalize_cloudwatch_event()` and checks SHA-256 idempotency in memory (`accepted` / `duplicate`) |

### Protected Production API (`/api/v1/*` — Scoped API Key Required)

Pass keys via `X-API-Key: <key>` or `Authorization: Bearer <key>` (query parameters are rejected with `401`).

| Method & Path | Scope | Purpose |
|---|---|---|
| `POST /api/v1/events/cloudwatch` | `ingest` | Validate, normalize, and atomically persist `incidents` + `event_records` + `outbox_messages` (`accepted` / `duplicate`) |
| `GET /api/v1/incidents` | `read` | Paginated incident list with `limit` (1–100), `offset` (≥ 0), `status`, `severity`, `q` (LIKE-escaped search), `sort_by` (`opened_at`, `updated_at`, `severity`, `status`, `alarm_name`), `sort_order` (`asc`, `desc`), and `has_more` |
| `GET /api/v1/dashboard/summary` | `read` | Real PostgreSQL aggregates: `total_incidents`, `by_status`, `by_severity`, `outbox_by_status`, `queue_by_state`, `events_by_processing_status`, `evidence_runs_total`, `evidence_runs_by_status`, `evidence_items_total`, `investigation_runs_total`, `investigation_runs_by_status`, `investigation_reports_total`, `recent_incidents` (`recent_limit` 1–20) |
| `GET /api/v1/incidents/{incident_id}` | `read` | Incident detail with `processing_status`, `outbox_status`, `queue_status`, `latest_evidence_run`, and safe `processing` object (no queue payloads, lease tokens, or raw errors) |
| `GET /api/v1/incidents/{incident_id}/evidence` | `read` | Paginated collected evidence items (`limit` 1–200, `offset` ≥ 0) |
| `GET /api/v1/incidents/{incident_id}/investigations` | `read` | Paginated investigation runs (`limit` 1–100, `offset` ≥ 0) |
| `GET /api/v1/incidents/{incident_id}/investigation` | `read` | Latest investigation run, report, and normalized findings |
| `GET /api/v1/investigations/{run_id}` | `read` | Investigation run, report, and findings by run UUID |

---

## Deployment & Database Continuity

- **Live deployment:** `https://sentinelops1-api.onrender.com` (Render Free Docker Web Service, `python:3.12-slim`, Uvicorn non-root PID 1).
- **Database continuity warning:** The current **Render PostgreSQL Free (`16.16`) database is expected to expire on 26 January 2027** (followed by a 14-day grace period before permanent deletion). A local custom-format `pg_dump` archive (`37,107` bytes, SHA-256 verified) has been restored cleanly in isolation (`11/11` tables, Alembic `0005_investigation`), with live source-to-restore row-count equality and non-empty-data recovery still to be verified during migration cutover.
- **Target migration plan:** Migrate to a persistent free-tier PostgreSQL `16` provider (recommended: Neon Free, evaluated in `reports/reliability/DATABASE_CONTINUITY_ASSESSMENT.md`) before expiry — keeping the existing Render database intact as rollback until post-cutover checks pass.

---

## Current Production Limitations

- **No background workers on Render Free:** `OutboxDispatcher` and `EventWorker` run in local Docker Compose (`SENTINELOPS_EMBEDDED_WORKER` is not implemented). Real events ingested in production stay `outbox_status: "pending"` until separate workers are deployed.
- **No live AWS or LLM integrations:** `SENTINELOPS_EVIDENCE_BACKEND` and `SENTINELOPS_INVESTIGATION_BACKEND` default to `disabled`. Only mocked CloudWatch collectors/SQS and `DeterministicFakeGateway` exist.
- **Free-tier hosting constraints:** Render Free web service sleeps after 15 minutes idle (cold-start latency applies), and Render Free PostgreSQL expires strictly after 30 days (**26 January 2027**).
- **Per-process rate limiting:** In-memory sliding-window counters reset on restart/sleep and are not shared across multiple replicas.
- **No manual trigger, approval, or remediation flows:** `POST /api/v1/incidents/{id}/investigations`, human approval workflows, and automated remediation are not implemented.

---

## Technology Stack

- **Backend:** Python 3.12+, FastAPI `0.115.12`, Pydantic `2.11.5`, Uvicorn `0.34.3`
- **Database & Migrations:** PostgreSQL `16`, SQLAlchemy `2.0.41`, Alembic `1.16.1`, psycopg `3.3.10`
- **Frontend:** Semantic HTML5, CSS custom properties, Vanilla ES Modules, inline-free SVG (zero build step, zero npm runtime)
- **Cloud SDK (lazy import):** `boto3` `1.43.97`
- **Containers & Testing:** Docker (multi-stage, non-root PID 1), Docker Compose, pytest `8.4.0`, httpx `0.28.1`

---

## Local Setup

### Option A — Full 5-Service Stack (Docker Compose)

Includes PostgreSQL, Alembic migration job, FastAPI Web UI & API, Outbox Dispatcher, and Event Worker:

```powershell
$env:SENTINELOPS_DB_PASSWORD = "<choose-a-local-password>"
docker compose -f docker-compose.yml up --build
```

Open `http://127.0.0.1:8000` (Landing page, `/dashboard`, `/incidents`, `/ingest`).

### Option B — Local Python + PostgreSQL

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r sentinelops\requirements-dev.txt
.venv\Scripts\python.exe -m pip install --no-deps -e .

# Set local DB vars (see .env.example; never commit .env)
$env:SENTINELOPS_ENV = "development"
$env:SENTINELOPS_DB_HOST = "127.0.0.1"
$env:SENTINELOPS_DB_PORT = "5432"
$env:SENTINELOPS_DB_NAME = "sentinelops"
$env:SENTINELOPS_DB_USER = "sentinelops"
$env:SENTINELOPS_DB_PASSWORD = "<local-password>"

docker compose -p sentinelops1 -f sentinelops\docker-compose.yml up -d
.venv\Scripts\python.exe -m alembic -c sentinelops\alembic.ini upgrade head

# Run in separate terminals:
.venv\Scripts\python.exe -m uvicorn sentinelops.main:app --reload
.venv\Scripts\python.exe -m sentinelops.queue.dispatcher_cli
.venv\Scripts\python.exe -m sentinelops.worker
```

---

## Testing

**Latest verified test suite (`159` collected tests):**
- **Local (without PostgreSQL):** **`117 passed, 0 failed, 42 skipped`** (`pytest sentinelops/tests`, `compileall -q sentinelops` pass, single Alembic head `0005_investigation`).
- **GitHub Actions CI (PostgreSQL `16.9`):** Runs byte-compilation, single-head Alembic check, full `upgrade head` → `downgrade base` → `upgrade head` cycle, and all **`159` tests** including the **`42` PostgreSQL integration tests** against `postgres:16.9-alpine` (`.github/workflows/ci.yml`).

```powershell
# Unit + UI + Demo isolation tests (no PostgreSQL required)
.venv\Scripts\python.exe -m pytest sentinelops\tests

# Full suite including PostgreSQL integration tests (database name MUST contain "test")
# $env:SENTINELOPS_TEST_DATABASE_URL = "postgresql+psycopg://<user>:<password>@127.0.0.1:5432/sentinelops_test"
.venv\Scripts\python.exe -m pytest sentinelops\tests
```

> **Safety warning:** PostgreSQL integration test fixtures drop and recreate all SentinelOps tables. Always use a dedicated disposable test database whose name contains `test`.

---

## Security Posture

- **Fail-closed production config:** `SENTINELOPS_ENV=production` requires `SENTINELOPS_AUTH_ENABLED=true` and two distinct `>= 32`-character keys (`SENTINELOPS_INGEST_API_KEY`, `SENTINELOPS_READ_API_KEY`), disables `/docs`/`/redoc`/`/openapi.json` by default, enables HSTS, and disallows wildcard `*` CORS origins.
- **Scoped auth & header safety:** Every `/api/v1/*` route enforces `ingest` or `read` scope via `X-API-Key` or `Authorization: Bearer` (never query params). Duplicate, conflicting, malformed, and non-ASCII headers return `401`.
- **Route-aware CSP:** API routes (`/api/v1/*`, `/api/demo/*`, `/api/system/*`) enforce `default-src 'none'; frame-ancestors 'none'` and `Cache-Control: no-store`; web UI routes enforce `default-src 'self'; script-src 'self'; style-src 'self'; frame-ancestors 'none'`.
- **Per-process rate limiting:** Bounded in-memory sliding-window limiter with HMAC-SHA256 bucket fingerprinting (raw API keys never stored). Effective limits multiply across workers/replicas and reset on restart.
- **Default-disabled external backends:** `SENTINELOPS_EVIDENCE_BACKEND=disabled`, `SENTINELOPS_INVESTIGATION_BACKEND=disabled`. See [SECURITY.md](SECURITY.md).

---

## Documentation

- [docs/PRODUCTION_VERIFICATION.md](docs/PRODUCTION_VERIFICATION.md) — Zero-write production verification report
- [docs/PROPOSED_ARCHITECTURE.md](docs/PROPOSED_ARCHITECTURE.md) — Long-term target design
- [docs/INGESTION_DESIGN.md](docs/INGESTION_DESIGN.md) · [docs/PERSISTENCE_DESIGN.md](docs/PERSISTENCE_DESIGN.md) · [docs/QUEUE_DESIGN.md](docs/QUEUE_DESIGN.md)
- [docs/EVIDENCE_COLLECTION_DESIGN.md](docs/EVIDENCE_COLLECTION_DESIGN.md) · [docs/PHASE_4_INVESTIGATION_DESIGN.md](docs/PHASE_4_INVESTIGATION_DESIGN.md)
- [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md)

---

## Provenance & Attribution

SentinelOps is derived from an MIT-licensed baseline originally created by **Prashant Thakur** in the **Beacon** project (`https://github.com/Prashant-thakur77/Beacon`, baseline commit `66a8ea8`). The full MIT License is preserved in [LICENSE](LICENSE), and detailed provenance is documented in [NOTICE](NOTICE).
