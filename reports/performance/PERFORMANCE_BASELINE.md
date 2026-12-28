# SentinelOps1.0 — Production Performance Baseline Report

> **Audit type:** Measurement-only baseline (zero application code, configuration, or database changes)  
> **Machine-readable dataset:** `reports/performance/baseline-results.json`

---

## 1. Audit Metadata & Environment

| Field | Value |
|---|---|
| **Audit Date (UTC)** | `2026-12-28` (`06:03:17 UTC` – `06:05:37 UTC`) |
| **Application Version** | `0.2.0` |
| **Deployed Git Commit (Render)** | `8d97270135ca2800cfae35c51681c828be22e94c` (PR #3) |
| **Local Git HEAD** | `5a4ee631ad5f1336872b136734a0066bc0c4cc80` (`docs/live-deploy-status-and-screenshot` — docs/screenshot only, no runtime change) |
| **Production URL** | `https://sentinelops1-api.onrender.com` |
| **Hosting** | Render Free (Docker, `python:3.12-slim`, Uvicorn, Cloudflare edge proxy) |
| **Database** | Render PostgreSQL Free `16.16` (expected expiry: **26 January 2027**) |
| **Active Backends** | `queue_backend=postgres`, `evidence_backend=disabled`, `investigation_backend=disabled`, `demo_mode_enabled=true`, `background_processing_enabled=false`, `auth_enabled=true`, `rate_limit_enabled=true` |
| **Client OS & Tools** | Windows; Python `3.12.10`, `httpx 0.28.1` (no `brotli`/`brotlicffi` installed), Node `v26.12.1`, `curl 8.23.0` |
| **Browser** | Built-in `webview_browser` (desktop `1280×800`, mobile `390×844`; `page.evaluate` disabled) |

> **Compression measurement note:** Render/Cloudflare served `Content-Encoding: br` on every HTTP response. Because `brotli`/`brotlicffi` is not installed in `.venv`, `httpx` returned the **exact Brotli-compressed wire byte size** (`wire_bytes_br`), not the decoded payload size. Uncompressed source file sizes from disk are recorded separately in Section 4.

---

## 2. Testing Methodology & Exact Commands

- **HTTP Baseline (Strictly Read-Only, Sequential):**
  - Tool: `baseline_http.py` using `httpx.Client(timeout=Timeout(90.0, connect=30.0), follow_redirects=False)` with HTTP/1.1 keep-alive and `Accept-Encoding: gzip, deflate, br`.
  - Cold/wake probe: 1 initial `GET /health/live` recorded separately and excluded from all warm-request statistics.
  - Primary endpoints: `1` warm-up + **`20` measured sequential GETs** per endpoint (`0.25s` sleep between requests).
  - Supplementary safe GET endpoints: `1` warm-up + **`10` measured sequential GETs** per endpoint (`0.25s` sleep between requests).
  - Percentiles: linear interpolation on sorted `200 OK` latencies. P99 on `n=20` is interpolated and should be treated as **directional only** (low statistical confidence).
  - Zero concurrency; zero `POST`, `PUT`, `PATCH`, or `DELETE` requests; zero credentials used.
- **Initial Wake Probe (excluded from warm stats):**
  - `GET /health/live` → `HTTP 200`, **`1,060.38 ms`** (container was already awake; true sleep-to-ready cold start was **not** captured during this window).
- **Frontend Audit:**
  - Read-only Demo Mode navigation on desktop (`1280×800`) and mobile (`390×844`) inspecting network requests, response headers, console errors, CSP violations, and element bounding boxes.
- **Backend / Database Analysis:**
  - Static code inspection of `sentinelops/main.py`, `sentinelops/ingestion/api.py`, `sentinelops/ingestion/security.py`, `sentinelops/database/{models,repository,session}.py`, `sentinelops/evidence/repository.py`, `sentinelops/investigation/repository.py`, and `sentinelops/web/demo.py`.
- **Pre-audit / Post-audit check:** `git status --short` verified before and after; `SENTINELOPS_FULL_APPLICATION_GAP_ANALYSIS.md` untouched.

---

## 3. Production Endpoint Baseline (Warm Sequential GETs)

### Primary Endpoints (`n = 20` each, `0.0%` error rate across all 160 requests)

| Endpoint | Status | Wire Bytes (`br`) | `Cache-Control` | `CF-Cache-Status` | Min (ms) | P50 (ms) | Mean (ms) | P95 (ms) | P99* (ms) | Max (ms) | Error % |
|---|---:|---:|---|---|---:|---:|---:|---:|---:|---:|---:|
| `/health/live` | `200` | `22` | *(none)* | `DYNAMIC` | 142.08 | **162.31** | 194.81 | 273.70 | 414.76 | 450.03 | 0.0% |
| `/health/ready` | `200` | `31` | *(none)* | `DYNAMIC` | 150.93 | **324.79** | 338.56 | 577.71 | 610.55 | 618.76 | 0.0% |
| `/api/system/capabilities` | `200` | `253` | `no-store` | `DYNAMIC` | 141.96 | **166.06** | 223.31 | 544.09 | 613.98 | 631.46 | 0.0% |
| `/` | `200` | `2,500` | *(none)* | `DYNAMIC` | 147.32 | **159.44** | 179.56 | 274.76 | 346.25 | 364.12 | 0.0% |
| `/dashboard` | `200` | `2,532` | *(none)* | `DYNAMIC` | 138.79 | **159.85** | 205.16 | 284.24 | 652.12 | 744.09 | 0.0% |
| `/incidents` | `200` | `2,215` | *(none)* | `DYNAMIC` | 137.21 | **160.52** | 250.33 | 749.78 | 1,202.09 | 1,315.17 | 0.0% |
| `/incidents/demo-001` | `200` | `1,582` | *(none)* | `DYNAMIC` | 145.71 | **159.32** | 430.47 | 1,990.03 | 3,114.47 | 3,395.57 | 0.0% |
| `/ingest` | `200` | `2,034` | *(none)* | `DYNAMIC` | 131.14 | **252.02** | 396.80 | 1,260.40 | 1,706.54 | 1,818.07 | 0.0% |

*\*P99 is interpolated from `n = 20` samples — directional only.*

**Key observation:**
- **`/health/ready` median is `324.79 ms` vs `/health/live` median of `162.31 ms` (`+162.48 ms`, `2.00×` slower).** Both are tiny JSON responses (`31 B` vs `22 B`); the extra ~`162 ms` reflects SQLAlchemy checkout `pool_pre_ping=True` (`SELECT 1`) **plus** the handler's `SELECT 1` round trip to PostgreSQL.
- Note on `/incidents/demo-001`: serves the same HTML template as any `/incidents/{id}` route; the seeded Demo Mode incident ID used in frontend testing is `11111111-demo-4000-8000-000000000001`.

### Supplementary Safe Read Endpoints (`n = 10` each, `0.0%` error rate across all 60 requests)

| Endpoint | Status | Wire Bytes (`br`) | `Cache-Control` | `CF-Cache-Status` | Min (ms) | P50 (ms) | Mean (ms) | P95 (ms) | Max (ms) | Error % |
|---|---:|---:|---|---|---:|---:|---:|---:|---:|---:|
| `/api/demo/summary` | `200` | `1,561` | `no-store` | `DYNAMIC` | 150.37 | 159.28 | 241.52 | 617.64 | 985.40 | 0.0% |
| `/api/demo/incidents` | `200` | `1,471` | `no-store` | `DYNAMIC` | 151.76 | 160.17 | 177.13 | 244.06 | 261.78 | 0.0% |
| `/api/demo/incidents/11111111-demo-4000-8000-000000000001` | `200` | `601` | `no-store` | `DYNAMIC` | 149.95 | 169.30 | 292.26 | 746.87 | 1,059.73 | 0.0% |
| `/static/styles.css` | `200` | `4,648` | *(none)* | `DYNAMIC` | 159.34 | 223.29 | 462.20 | 1,469.15 | 2,280.96 | 0.0% |
| `/static/common.js` | `200` | `2,925` | *(none)* | `DYNAMIC` | 140.56 | 485.65 | 439.87 | 776.09 | 846.93 | 0.0% |
| `/static/dashboard.js` | `200` | `2,382` | *(none)* | `DYNAMIC` | 151.65 | 160.90 | 180.00 | 242.12 | 268.39 | 0.0% |

All static assets and HTML templates already emit `ETag` headers via Starlette `StaticFiles`/`FileResponse`, **but emit zero `Cache-Control` headers**, leaving `CF-Cache-Status: DYNAMIC` and forcing browsers to re-request every asset from the Render origin (with tail spikes up to `2,280.96 ms` on `styles.css`).

---

## 4. Frontend Performance Observations

### Desktop (`1280×800`) Network & Asset Inventory

| Page | HTTP | Requests | Est. Total Wire (`br` B)* | Failed | Console Errors | CSP Violations | API Calls Made on Load |
|---|---:|---:|---:|---:|---:|---:|---|
| Home (`/`) | `200` | **8** | **12,952 B** | 0 | 0 | 0 | `/api/system/capabilities`, `/health/ready` |
| Dashboard (`/dashboard`) | `200` | **8** | **14,583 B** | 0 | 0 | 0 | `/api/system/capabilities`, `/api/demo/summary`, `/health/ready` |
| Incidents (`/incidents`) | `200` | **6** | **13,006 B** | 0 | 0 | 0 | `/api/demo/incidents?limit=10&offset=0&sort_by=opened_at&sort_order=desc` |
| Incident Detail (`/incidents/11111111-demo-4000-8000-000000000001`) | `200` | **9** | **15,308 B** | 0 | 0 | 0 | `/{id}`, `/{id}/evidence`, `/{id}/investigation`, `/api/system/capabilities` |
| Ingestion (`/ingest`) | `200` | **5** | **11,696 B** | 0 | 0 | 0 | *(none)* |

*\*Browser reported `content-length: null` for `/static/styles.css` (chunked); its `4,648 B` Brotli wire size is taken from the direct `httpx` baseline measurement.*

- **Zero external CDN requests**; zero inline scripts; strict CSP active (`default-src 'self'; script-src 'self'; ...`).
- **Uncompressed source asset sizes on disk:** `styles.css` (`18,743 B`), `incident_detail.js` (`11,424 B`), `dashboard.html` (`10,177 B`), `common.js` (`9,308 B`), `dashboard.js` (`7,980 B`), `incidents.html` (`7,847 B`), `landing.html` (`7,087 B`), `ingest.html` (`6,915 B`), `architecture.svg` (`6,116 B`), `ingest.js` (`5,675 B`), `incident_detail.html` (`5,296 B`), `incidents.js` (`4,550 B`), `landing.js` (`2,694 B`), `favicon.svg` (`408 B`).
- **Timing metrics NOT MEASURED:** `responseStart`, `responseEnd`, `domContentLoadedEventEnd`, `loadEventEnd`, and Core Web Vitals (`LCP`, `INP`, `CLS`) were **NOT MEASURED** because the browser tool runs in an isolated worker where `page.evaluate` is disabled.

### Mobile Viewport (`390×844`)

- `document.documentElement.scrollWidth` via JS: **NOT MEASURED** (`page.evaluate` unsupported).
- Bounding-box check confirmed:
  - `/`: `html`/`body`/`header`/`main` width = `375.2px` (`390px` minus scrollbar), `table` width = `337.45px`, `0` console errors.
  - `/dashboard`: `html`/`body` width = `375.2px`, single-column KPI cards (`343.2px`), `Recent Incidents` table (`459.18px`) contained inside its scrollable wrapper without expanding `body`/`html`, `0` failed requests, `0` console errors.

---

## 5. Backend & Database Analysis (Static Code Inspection)

> Live production `/api/v1/*` timings and PostgreSQL `EXPLAIN ANALYZE` plans were **not executed** (no credentials used, no production writes, Docker Desktop stopped locally). Counts below are verified directly from SQLAlchemy code paths.

| Route | SQL Queries (excl. `pool_pre_ping`) | Code Reference & Findings |
|---|---:|---|
| `GET /health/live` | `0` | No DB session acquired. |
| `GET /health/ready` | `1` *(+`1` `pre_ping` = **2**)* | `session.py:47` sets `pool_pre_ping=True`; `api.py:199` executes `SELECT 1`. Observed median delta vs `/health/live`: **`+162.48 ms`**. |
| `GET /api/system/capabilities` | `0` | Reads 3 `os.getenv` vars per call (`api.py:55-83`). Trivial overhead; no DB access. |
| `GET /api/demo/*` | `0` | Bounded thread-safe `OrderedDict` (`demo.py:32`, max `50` user submissions). Zero DB access. |
| `GET /api/v1/dashboard/summary` | **12** | `repository.py:239-317`: 10 separate aggregate/count queries + `self.list_incidents()` (which runs a duplicate `COUNT(*)` plus `SELECT` with 3 `LEFT OUTER JOIN`s). |
| `GET /api/v1/incidents` | **2** | `repository.py:146-237`: `COUNT(*)` + paginated `SELECT` with 3 `LEFT OUTER JOIN`s. When `q` is set, uses leading-wildcard `ILIKE '%...%'` across 5 unindexed columns. |
| `GET /api/v1/incidents/{id}` | **5** | `api.py:370-392`: `Incident` PK get + latest `EvidenceCollectionRun` (`ORDER BY created_at DESC`, no `(incident_id, created_at)` index) + joined `Event/Outbox/Queue` + `COUNT(EvidenceItem)` + latest `InvestigationRun`+`Report`. |
| `GET /api/v1/incidents/{id}/evidence` | **3** | `api.py:445` calls `evidence_repo.get_incident()` (**2 queries**) and discards `latest_run` (`_`), then runs `list_evidence()`. |
| `GET /api/v1/incidents/{id}/investigations` | **3** | `api.py:491` calls `evidence_repo.get_incident()` (**2 queries**) and discards `latest_run` (`_`), then runs `list_runs_for_incident()`. |
| `GET /api/v1/incidents/{id}/investigation` | **5** | `api.py:516` calls `evidence_repo.get_incident()` (**2 queries**) and discards `latest_run` (`_`), then runs 3 queries in `get_latest_run_with_report()`. |
| `GET /api/v1/investigations/{run_id}` | **3** | `investigation/repository.py:353-377`: `run` PK get + `report` + `findings`. |

**Missing database indexes verified in `sentinelops/database/models.py`:**
- `incidents`: only `PK(id)` and `UNIQUE(dedupe_key)`. **No indexes** on `opened_at`, `updated_at`, `status`, or `severity` (all used in `list_incidents()` filtering/sorting).
- `evidence_collection_runs`: has `(incident_id, status)`, **no index** on `(incident_id, created_at)` used by `ORDER BY created_at DESC LIMIT 1`.
- No N+1 loops inside `list_incidents()` or `list_evidence()` (properly batched/joined).
- **No pagination gaps found**: all list endpoints enforce bounded `limit` (`1–100` incidents/investigations, `1–200` evidence) and `offset >= 0`.
- **Sync FastAPI/SQLAlchemy model**: endpoints are synchronous `def` running in FastAPI's AnyIO threadpool with synchronous `psycopg3` — fine for free-tier low concurrency, though each DB round trip blocks a threadpool worker.

---

## 6. Measurement Limitations (`NOT MEASURED`)

1. **Browser NavigationTiming** (`responseStart`, `responseEnd`, `domContentLoadedEventEnd`, `loadEventEnd`) — `NOT MEASURED` (`page.evaluate` unavailable in built-in browser tool; run local Playwright or Chrome DevTools for future comparisons).
2. **Core Web Vitals** (`LCP`, `INP`, `CLS`) — `NOT MEASURED`.
3. **Direct `document.documentElement.scrollWidth` via JS** — `NOT MEASURED` (bounding-box checks used instead).
4. **Authenticated `/api/v1/*` live latency & throughput** — `NOT MEASURED` (requires production API keys; zero-write rule).
5. **PostgreSQL `EXPLAIN ANALYZE` plans & pool wait metrics** — `NOT MEASURED` (Docker Desktop stopped locally; no direct production DB probing).
6. **True Render Free sleep-to-wake cold start** — `NOT MEASURED` (container was already warm; first wake probe took `1,060.38 ms`).
7. **Write (`POST`) throughput & concurrent load behavior** — `NOT MEASURED` (excluded to protect free-tier production).

---

## 7. Percentage Improvement Comparison Framework

Use these exact formulas for future before/after optimization audits:

- **Latency reduction (%):**
  `((Baseline Latency - New Latency) / Baseline Latency) * 100`
- **Throughput improvement (%):**
  `((New Throughput - Baseline Throughput) / Baseline Throughput) * 100`
- **Database query reduction (%):**
  `((Baseline Queries - New Queries) / Baseline Queries) * 100`

### Comparison Rules
Every comparison MUST match: same endpoint, same environment (Render Free vs local PG), same workload (sequential GET, same sample size `n`), and same tool/method. Always report **raw before/after values** alongside percentage change (do not confuse `%` improvement with percentage-point changes).

### Template

| Metric / Endpoint | Environment | Method / `n` | Baseline (Raw) | Post-Opt (Raw) | % Change |
|---|---|---|---:|---:|---:|
| `GET /health/ready` P50 latency | Render Free | httpx keep-alive, `n=20` | `324.79 ms` | `TBD` | `TBD` |
| `GET /static/styles.css` P50 latency | Render Free | httpx keep-alive, `n=10` | `223.29 ms` | `TBD` | `TBD` |
| `GET /api/v1/dashboard/summary` SQL queries | Static / PG | Code + SQLAlchemy counter | `12 queries` | `TBD` | `TBD` |
| `GET /api/v1/incidents/{id}/evidence` SQL queries | Static / PG | Code + SQLAlchemy counter | `3 queries` | `TBD` | `TBD` |
| `GET /api/v1/incidents/{id}/investigation` SQL queries | Static / PG | Code + SQLAlchemy counter | `5 queries` | `TBD` | `TBD` |

---

## 8. Ranked Bottlenecks & Optimization Recommendations

| Priority | Issue | Baseline Evidence | Expected Benefit | Risk |
|---|---|---|---|---|
| **P1** | **Missing `Cache-Control` headers on `/static/*` assets** (`security.py:372-399`) | Every `/static/*` asset returns `Cache-Control: None` and `CF-Cache-Status: DYNAMIC`; browsers re-fetch all 5–9 resources on every page load (`styles.css` P50 `223.29 ms`, max `2,280.96 ms`; `common.js` P50 `485.65 ms`). | Eliminates repeat origin fetches for CSS/JS/SVG via browser + edge caching; lowers page-load tail latency and free-tier origin load. | **Low** — use versioned URLs (`?v=...`) or short `max-age` + `stale-while-revalidate` so deploys don't serve stale JS/CSS. |
| **P2** | **`get_dashboard_summary()` executes 12 sequential SQL queries** (`repository.py:239-317`) | 10 separate `COUNT`/`GROUP BY` statements + duplicate `COUNT(*)` via `list_incidents()`. Given `/health/ready` shows `+162.48 ms` delta for 2 DB round trips vs `/health/live`, excessive sequential round trips amplify `/api/v1/dashboard/summary` latency significantly. | Consolidating counts (single query per table / CTE) and skipping duplicate `COUNT(*)` reduces SQL round trips cleanly and keeps dashboard fast as data grows. | **Low** — strictly internal query refactor, covered by existing PostgreSQL integration tests. |
| **P3** | **Wasted `latest_run` query on 3 `/api/v1/incidents/{id}/*` endpoints** (`api.py:445,491,516`) | All 3 endpoints call `evidence_repo.get_incident()` (2 SQL queries) and discard `latest_run` (`_`). | Saves 1 unnecessary DB round trip on every `/evidence`, `/investigations`, and `/investigation` call by checking incident existence directly (`session.get`). | **Very Low** — drop-in replacement, covered by existing tests. |
| **P4** | **Missing indexes on `incidents` & `evidence_collection_runs`** (`models.py:27-29,121`) | `incidents` has no index on `opened_at`, `updated_at`, `status`, or `severity`; `evidence_collection_runs` lacks `(incident_id, created_at)`. `list_incidents()` also uses leading-wildcard `ILIKE '%...%'` across 5 columns. | Prevents full sequential scans on listing, filtering, sorting, and latest-run lookups once table rows grow. | **Medium** — requires a new Alembic migration (`0006_*`); defer until after DB continuity migration (Neon Free). |
| **P5** | **`pool_pre_ping=True` overhead on `/health/ready`** (`session.py:47`, `api.py:199`) | `/health/ready` P50 (`324.79 ms`) is `2.00×` `/health/live` (`162.31 ms`). `pool_pre_ping` adds a ping before `SELECT 1` itself runs. | For `/health/ready` specifically, avoiding duplicate ping/probe cuts readiness latency roughly in half while keeping `pool_pre_ping` for other routes (or keeping `pool_pre_ping` and running the check on checkout directly). | **Low** — do **not** disable `pool_pre_ping` globally because serverless/free DBs (especially Neon scale-to-zero) drop idle connections. |

*Secondary (low-priority) note:* `_read_runtime_capabilities()` (`api.py:55`) reads 3 `os.getenv` vars per call on `/api/system/capabilities` and `/api/v1/incidents/{id}` — negligible compared to network/DB latency.
