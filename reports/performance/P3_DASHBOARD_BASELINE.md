# SentinelOps1.0 — P3 Dashboard Summary Baseline Report

> **Branch:** `perf/p3-dashboard-query-consolidation` (base: `origin/main` `ff85e27`, containing merged PR #6 and PR #7)  
> **Target:** `IncidentRepository.get_dashboard_summary()` (`sentinelops/database/repository.py:239-317`) and `GET /api/v1/dashboard/summary` (`sentinelops/ingestion/api.py:321-330`)  
> **Status:** Recorded **before** any P3 code changes.

---

## 1. Environment & Dataset

| Field | Value |
|---|---|
| **OS / Runtime** | Windows; Python `3.12.10`, SQLAlchemy `2.0.41`, FastAPI `0.115.12`, pytest `8.4.0` |
| **Database** | Live local PostgreSQL unavailable (Docker Desktop stopped); SQL compiled with `postgresql.dialect()` via recording `Session` |
| **Dataset (unit/recording harness)** | `3` incidents (`1 received`, `2 evidence_ready`; `2 critical`, `1 low`), `3` outbox (`1 pending`, `2 published`), `2` queue (`published`), `3` events (`1 accepted`, `2 processed`), `2` evidence runs (`complete`), `5` evidence items, `2` investigation runs (`completed`), `2` investigation reports |
| **Call sites verified** | `sentinelops/ingestion/api.py:327` (`GET /api/v1/dashboard/summary`) — only production caller |
| **Caching / Auth / Tenant Scope** | `Cache-Control: no-store`; `read` API key scope required (`401`/`403` before any DB query); no time-window parameter or multi-tenant column exists |
| **Warm-up & Sample Size** | `1` warm-up + `n = 100` sequential calls for Python/ORM & `TestClient` overhead timings |

---

## 2. Exact Baseline SQL Statements (`12` Statements per Request)

Measured via SQLAlchemy statement instrumentation compiled with `postgresql.dialect()` (excluding checkout `pool_pre_ping`, which applies identically before and after):

| # | Method | SQL Statement | Redundancy |
|---:|---|---|---|
| 1 | `scalar` | `SELECT count(incidents.id) AS count_1 FROM incidents` | **Duplicate** — identical to `#11` and derivable from `sum(by_status.values())` |
| 2 | `execute` | `SELECT incidents.status, count(incidents.id) FROM incidents GROUP BY incidents.status` | Can merge via `UNION ALL` |
| 3 | `execute` | `SELECT incidents.severity, count(incidents.id) FROM incidents GROUP BY incidents.severity` | Can merge via `UNION ALL` |
| 4 | `execute` | `SELECT outbox_messages.status, count(outbox_messages.id) FROM outbox_messages GROUP BY outbox_messages.status` | Can merge via `UNION ALL` |
| 5 | `execute` | `SELECT local_queue_messages.state, count(local_queue_messages.id) FROM local_queue_messages GROUP BY local_queue_messages.state` | Can merge via `UNION ALL` |
| 6 | `execute` | `SELECT event_records.processing_status, count(event_records.id) FROM event_records GROUP BY event_records.processing_status` | Can merge via `UNION ALL` |
| 7 | `execute` | `SELECT evidence_collection_runs.status, count(evidence_collection_runs.id) FROM evidence_collection_runs GROUP BY evidence_collection_runs.status` | Can merge via `UNION ALL` |
| 8 | `scalar` | `SELECT count(evidence_items.id) FROM evidence_items` | Can merge via `UNION ALL` |
| 9 | `execute` | `SELECT investigation_runs.status, count(investigation_runs.id) FROM investigation_runs GROUP BY investigation_runs.status` | Can merge via `UNION ALL` |
| 10 | `scalar` | `SELECT count(investigation_reports.id) FROM investigation_reports` | Can merge via `UNION ALL` |
| 11 | `scalar` | `SELECT count(incidents.id) AS count_1 FROM incidents` *(from `list_incidents()`)* | **Duplicate** — result discarded (`recent, _ = ...`) |
| 12 | `execute` | `SELECT incidents.*, event_records.processing_status, outbox_messages.status, local_queue_messages.state FROM incidents LEFT OUTER JOIN ... ORDER BY opened_at DESC, id DESC LIMIT ? OFFSET ?` | Required for `recent_incidents` |

**Findings:**
- Total SQL statements per dashboard request: **`12`** (constant — no N+1 loop).
- **2 exact duplicate `COUNT(*)` queries** (`#1` and `#11`) plus **10 sequential aggregate round trips** (`#1`–`#10`).
- `incidents` is queried **4 separate times** (`#1`, `#2`, `#3`, `#11`) before fetching recent rows (`#12`).

---

## 3. Baseline Timing Measurements (`n = 100`, no live DB)

| Metric | P50 | Mean | P95 | Notes |
|---|---:|---:|---:|---|
| **SQL query count** | **`12`** | **`12`** | **`12`** | Exact instrumented statement count |
| **Repo Python/ORM construction time (no DB)** | `0.145 ms` | `0.153 ms` | `0.209 ms` | `RecordingSession` only — excludes DB network/execution |
| **`TestClient` API response time (no DB)** | `2.252 ms` | `2.467 ms` | `2.834 ms` | In-process FastAPI + auth + JSON serialization — excludes DB |
| **Live PostgreSQL execution time** | `NOT MEASURED` | `NOT MEASURED` | `NOT MEASURED` | Docker Desktop stopped locally |
| **Production `/api/v1/dashboard/summary` latency** | `NOT MEASURED` | `NOT MEASURED` | `NOT MEASURED` | Requires production READ key (not requested/used) |

---

## 4. Limitations

- Live PostgreSQL DB execution time and `EXPLAIN ANALYZE` plans were **not** measurable locally because Docker Desktop is stopped (`dockerDesktopLinuxEngine` unavailable).
- Local `TestClient` timings exclude PostgreSQL network round-trip latency; on remote Render PostgreSQL (`sentinelops1-api` → `sentinelops1-db`), eliminating 10 sequential round trips is expected to yield a substantially larger wall-clock benefit than in-process mock timings show (not quantified here without production measurement).
