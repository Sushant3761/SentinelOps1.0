# SentinelOps1.0 — P2: Subresource Endpoint Query Reduction

> **Branch:** `perf/p2-query-reduction` (branched from `origin/main` `e7f9df5`)  
> **Status:** Implemented and **locally verified via SQLAlchemy statement instrumentation + unit tests**. Live PostgreSQL `before_cursor_execute` assertion is included in the integration suite and will execute in GitHub Actions CI on PR (Docker Desktop is stopped locally).

---

## 1. Root Cause

In `sentinelops/ingestion/api.py` (lines `445`, `491`, `516` prior to this change), three read endpoints called `evidence_repo.get_incident(session, incident_id)` solely to verify that the incident exists before querying its subresource:

```python
incident, _ = evidence_repo.get_incident(session, incident_id)
```

Because `EvidenceRepository.get_incident()` (`sentinelops/evidence/repository.py:256`) executes **two** SQL queries — loading the full 12-column `Incident` ORM row **and** querying the latest `EvidenceCollectionRun` ordered by `created_at DESC LIMIT 1` — every `200 OK` call to those three endpoints performed an unnecessary `evidence_collection_runs` query (and discarded the result with `_`) and hydrated all 12 `Incident` columns (including `resource_ref VARCHAR(1024)`).

Note: `GET /api/v1/incidents/{incident_id}` (`api.py:376`) genuinely uses both `incident` and `latest_run`, so `EvidenceRepository.get_incident()` was left untouched.

---

## 2. Implementation

1. Added `EvidenceRepository.incident_exists(session, incident_id) -> bool` in `sentinelops/evidence/repository.py`:
   ```python
   def incident_exists(self, session: Session, incident_id: UUID) -> bool:
       """Check incident existence via a single PK lookup without loading the full row or runs."""
       return (
           session.scalar(select(Incident.id).where(Incident.id == incident_id).limit(1))
           is not None
       )
   ```
   Emitted PostgreSQL SQL:
   ```sql
   SELECT incidents.id FROM incidents WHERE incidents.id = %(id_1)s::UUID LIMIT %(param_1)s
   ```
2. Updated the three call sites in `sentinelops/ingestion/api.py` (`get_incident_evidence`, `list_incident_investigations`, `get_latest_incident_investigation`) to call `if not evidence_repo.incident_exists(session, incident_id): raise HTTPException(status_code=404, ...)`.
3. Preserved identically: authentication (`read_router` dependency executes before any DB lookup), response schemas, HTTP status codes (`200`, `401`, `403`, `404`, `422`, `503`), transaction boundaries, and error logging. *(SentinelOps uses single-scope API keys with no multi-tenant column; existing lookup semantics are preserved.)*

---

## 3. Measured SQL Query Counts (Before vs. After)

Formula: `Query reduction (%) = ((Baseline Queries - New Queries) / Baseline Queries) × 100`

Measured via SQLAlchemy statement instrumentation compiled with `postgresql.dialect()` (excluding checkout `pool_pre_ping`, which applies identically before and after):

| Endpoint | Scenario | Baseline Queries | After Queries | Queries Eliminated | Query Reduction (%) |
|---|---|---:|---:|---:|---:|
| `GET /api/v1/incidents/{id}/evidence` | Existing (`200`) | `3` | **`2`** | `1` | **`33.33%`** |
| `GET /api/v1/incidents/{id}/investigations` | Existing (`200`) | `3` | **`2`** | `1` | **`33.33%`** |
| `GET /api/v1/incidents/{id}/investigation` | Existing w/ report (`200`) | `5` | **`4`** | `1` | **`20.00%`** |
| Combined (1 call to each subresource) | Existing (`200`) | `11` | **`8`** | `3` | **`27.27%`** |
| Any of the 3 subresource endpoints | Missing (`404`) | `1` *(full row)* | **`1`** *(`id` only)* | `0` | **`0.00%`** *(reduced column payload)* |
| Any of the 3 subresource endpoints | Unauthenticated (`401`) | `0` | **`0`** | `0` | `0.00%` |

*(Raw statement lists captured before and after editing are recorded in this session; `evidence_collection_runs` no longer appears in any of the three endpoints' emitted SQL.)*

---

## 4. Regression Tests Added

In `sentinelops/tests/test_backend_apis.py`:
1. **`test_incident_subresource_endpoints_skip_latest_run_lookup`** (runs without PostgreSQL):
   - Verifies exact query counts (`2`, `2`, `4` on `200`; `1` on `404`; `0` on `401`).
   - Verifies `SELECT incidents.id` is used and `evidence_collection_runs` is absent from all emitted SQL.
2. **PostgreSQL `before_cursor_execute` assertion** added inside `test_postgres_phase_ab_sorting_aggregates_processing_and_demo_isolation`:
   - Runs against real PostgreSQL rows (real incident, evidence run/item, investigation run/report) in CI.
   - Filters bare `SELECT 1` (`pool_pre_ping`), asserts exact cursor counts (`2`, `2`, `4` on `200`; `1` on `404`), and asserts zero queries touch `evidence_collection_runs`.

### Exact Local Test Results
```powershell
.venv\Scripts\python.exe -m compileall -q sentinelops
.venv\Scripts\python.exe -m pytest sentinelops\tests
# 114 passed, 42 skipped, 1 warning in 5.01s
```
*(42 PostgreSQL integration tests skipped locally because Docker Desktop is not running on this machine.)*

---

## 5. Limitations

1. **No local PostgreSQL runtime latency / `EXPLAIN ANALYZE` measurement:** Docker Desktop is stopped locally, so query counts were measured via SQLAlchemy statement instrumentation rather than live database execution time or API P50/P95. Live PostgreSQL cursor execution verification will run in GitHub Actions CI when PR is opened.
2. **No production `/api/v1/*` latency claim:** Authenticated production reads were not executed (no credentials requested/used; production DB currently has `0` application rows).
3. **Unchanged immutable baseline:** `reports/performance/PERFORMANCE_BASELINE.md` and `reports/performance/baseline-results.json` were not modified.
