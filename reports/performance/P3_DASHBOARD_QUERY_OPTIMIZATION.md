# SentinelOps1.0 — P3 Dashboard Summary Query Optimization

> **Branch:** `perf/p3-dashboard-query-consolidation` (base: `origin/main` `ff85e27`, including PR #6 and PR #7)  
> **Baseline reference:** `reports/performance/P3_DASHBOARD_BASELINE.md`  
> **Status:** Implemented and **locally verified** (unit tests + SQLAlchemy `postgresql.dialect()` instrumentation + `TestClient` checks). Live PostgreSQL `before_cursor_execute` assertion (`== 2` queries + `UNION ALL` execution on `postgres:16.9-alpine`) is included in `test_postgres_phase_ab_sorting_aggregates_processing_and_demo_isolation` and will execute in GitHub Actions CI when the PR is opened.

---

## 1. Root Cause

`IncidentRepository.get_dashboard_summary()` (`sentinelops/database/repository.py`) previously executed **12 sequential SQL round trips** per `GET /api/v1/dashboard/summary` request:
- `2` duplicate `SELECT count(incidents.id) FROM incidents` queries (`#1` direct, `#11` inside `list_incidents()`, whose `total` return value was discarded with `_`).
- `7` separate `GROUP BY` aggregate queries and `2` separate `COUNT(*)` queries across 7 tables.
- `1` `recent_incidents` query (`LEFT OUTER JOIN` on `event_records`, `outbox_messages`, `local_queue_messages`).
- `incidents` alone was scanned **4 times** per request.

---

## 2. Optimization Implemented

1. **Consolidated all 9 aggregate/count queries into 1 single `UNION ALL` query** using SQLAlchemy `union_all()` + hardcoded `literal_column()` metric labels and `NULL::varchar` for scalar counts (`evidence_item`, `investigation_report`), avoiding bind-parameter type ambiguity in PostgreSQL `UNION ALL`.
   - `total_incidents`, `evidence_runs_total`, and `investigation_runs_total` are derived cleanly via `sum(...)` over their respective `NOT NULL` status dictionaries — eliminating the redundant `COUNT(*)` query (`#1`).
   - Empty-table scalar counts (`evidence_items`, `investigation_reports`) return `('...', NULL, 0)` cleanly.
2. **Added backwards-compatible `include_total: bool = True` to `IncidentRepository.list_incidents()`** and called it with `include_total=False` inside `get_dashboard_summary()`, eliminating the duplicate `COUNT(*)` query (`#11`). Default `include_total=True` preserves `GET /api/v1/incidents` behavior 100%.
3. **Preserved strictly:** response schema, all 13 field names, counts, severity/status breakdowns, empty-database behavior, `recent_limit` clamping (`1..20`), auth (`401`/`403` before any DB query), `Cache-Control: no-store`, and error handling. *(Note: `get_dashboard_summary()` has no time-window parameter and no multi-tenant column.)*
4. **Zero** new dependencies, **zero** Redis/external infrastructure, **zero** Alembic migrations.

---

## 3. Before vs. After Measurements

Formulas:
- `Query reduction (%) = ((Baseline Queries - New Queries) / Baseline Queries) × 100`
- `Latency reduction (%) = ((Baseline - New) / Baseline) × 100`

| Metric | Before | After | Improvement | Measurement Scope |
|---|---:|---:|---:|---|
| **SQL query count** (`get_dashboard_summary()`) | **`12`** | **`2`** | **`83.33%`** *(10 eliminated)* | Exact SQLAlchemy `postgresql.dialect()` instrumentation (excl. `pool_pre_ping`) |
| **Scans of `incidents` table** | **`4`** | **`3`** *(status, severity, recent)* | **`25.00%`** | Static SQL inspection |
| **Duplicate `COUNT(incidents.id)` queries** | **`2`** | **`0`** | **`100.00%`** | Exact SQL inspection |
| **DB execution time** (`postgres:16.9-alpine`) | `NOT MEASURED` | `NOT MEASURED` | `NOT MEASURED` | Docker Desktop stopped locally; CI verifies execution |
| **API response time — `TestClient` P50 (no DB, `n=100`)** | `2.252 ms` | `2.249 ms` | `+0.13%` | In-process mock session only — excludes DB network RTT |
| **API response time — `TestClient` mean (no DB, `n=100`)** | `2.467 ms` | `2.293 ms` | `+7.05%` | In-process mock session only — excludes DB network RTT |
| **API response time — `TestClient` P95 (no DB, `n=100`)** | `2.834 ms` | `2.587 ms` | `+8.72%` | In-process mock session only — excludes DB network RTT |
| **Repo ORM construction P50 (no DB, `n=100`)** | `0.145 ms` | `0.180 ms` | `-24.14%` *(+0.035 ms)* | Building 1 9-branch `union_all` AST takes ~35 µs more in Python; dwarfed by eliminating 10 DB round trips |
| **Production `/api/v1/dashboard/summary` latency** | `NOT MEASURED` | `NOT MEASURED` | `NOT MEASURED` | Requires production READ key; not deployed |

> **Honesty note:** Do **not** present the in-process `TestClient` timings above as production latency reductions. The verified optimization is the **`83.33%` SQL query reduction (`12 → 2` round trips)**. On networked PostgreSQL, eliminating 10 sequential round trips avoids 10× RTT overhead per dashboard load (exact production ms savings will depend on host-to-DB RTT and table size).

---

## 4. Tests Added & Executed

In `sentinelops/tests/test_backend_apis.py`:
- Updated `test_dashboard_summary_aggregates_real_counts_and_is_bounded` — asserts `len(session.statements) == 2`, `UNION ALL`, `GROUP BY incidents.status/severity`, `NULL::varchar`, and exact response values.
- Added `test_dashboard_summary_empty_database` — verifies all zero/empty defaults and `2` queries.
- Added `test_dashboard_summary_multiple_groups_and_optional_null_relations` — verifies all 5 severities, 4 statuses, missing queue rows, `None` optional join fields, and `recent_limit=50` clamped to `20`.
- Added `test_list_incidents_include_total_false_skips_count_query` — verifies `include_total=False` emits `1` query with no `count(`.
- Extended `test_postgres_phase_ab_sorting_aggregates_processing_and_demo_isolation` — live `before_cursor_execute` assertion requiring `len(executed_sql) == 2` and `"UNION ALL" in executed_sql[0]` on real PostgreSQL rows.
- Existing `test_dashboard_summary_auth_and_validation` (`401`/`403`/`422`) and `test_api_security.py` remain intact and passing.
- Time-window boundaries and multi-tenant isolation are not applicable because `get_dashboard_summary()` has neither parameter nor tenant column.

### Exact Local Verification Output
- `compileall -q sentinelops`: **PASS**
- `alembic -c sentinelops/alembic.ini heads`: **`0005_investigation (head)`**
- `pytest sentinelops/tests`: **`117 passed, 42 skipped, 1 warning in 3.50s`** *(42 PG integration tests skipped locally because Docker Desktop is stopped)*.

---

## 5. Limitations

1. Local PostgreSQL DB execution time and `EXPLAIN ANALYZE` plans were **not** measured (Docker Desktop stopped locally).
2. No production `/api/v1/dashboard/summary` latency claim (not deployed; no production credentials used).
3. `P1` and `P2` reports and immutable `PERFORMANCE_BASELINE.md` / `baseline-results.json` remain untouched.
