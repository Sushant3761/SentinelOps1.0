# SentinelOps1.0 — P4 Index Optimization Readiness Assessment

- **Audit Date:** 28 December 2026
- **Repository:** `Sushant3761/SentinelOps1.0` (`origin/main` commit `1209324`, merged PR #8)
- **Schema Revision:** `0005_investigation` (`11` tables)
- **Status:** **ASSESSMENT ONLY — gated on database continuity (Neon migration) being addressed and approved. Zero indexes added or removed.**

---

## 1. Execution Environment & `EXPLAIN ANALYZE` Limitation

- **Local PostgreSQL availability:** **Unavailable.** Docker Desktop daemon is stopped (`npipe:////./pipe/docker_engine` unavailable), and `psql`/`pg_restore` are not installed on host PATH.
- **Production query plans:** **Not executed** (strictly prohibited — no modifying or expensive queries against production; production database also had `0` application rows at last backup).
- **Consequence:** All bottleneck evidence below is **static DDL + SQL AST evidence** verified directly from `sentinelops/migrations/versions/0001–0005`, `sentinelops/database/models.py`, and repository SQL queries. **No `EXPLAIN ANALYZE` timings are fabricated.** Live `EXPLAIN (ANALYZE, BUFFERS)` verification against a seeded disposable PostgreSQL `16.x` container (e.g., `10,000+` incidents) is a mandatory gate **before** implementing any P4 index migration.

---

## 2. Complete Inventory of Existing Indexes (Verified from Migrations `0001–0005`)

| Table | Index / Unique Constraint | Columns | Used By Code? | Notes |
|---|---|---|---|---|
| `incidents` | `incidents_pkey` | `(id)` | Yes | PK lookup (`incident_exists`, `session.get`) |
| `incidents` | `uq_incidents_dedupe_key` | `(dedupe_key)` | Yes | `ON CONFLICT`, `list_incidents` / `get_processing_state` LEFT JOINs |
| `event_records` | `event_records_pkey` | `(id)` | Yes | `finalize_run()` lookup |
| `event_records` | `uq_event_records_dedupe_key` | `(dedupe_key)` | Yes | Joins, worker lookup |
| `event_records` | `ix_event_records_incident_id` | `(incident_id)` | FK/cascade | Good for `ON DELETE CASCADE` |
| `audit_events` | `audit_events_pkey` | `(id)` | Insert only | Write-only table currently |
| `audit_events` | `ix_audit_events_incident_occurred` | `(incident_id, occurred_at)` | **No read query** | Only written in evidence/investigation repos; keep if audit UI/API planned |
| `outbox_messages` | `outbox_messages_pkey` | `(id)` | Yes | Dispatcher update by ID |
| `outbox_messages` | `outbox_messages_dedupe_key_key` | `(dedupe_key)` | Yes | LEFT JOIN in `list_incidents` / `get_processing_state` |
| `outbox_messages` | `ix_outbox_status_created` | `(status, created_at)` | Partial | Includes unbounded `published` rows; lacks `next_attempt_at` / `lease_expires_at` |
| `local_queue_messages` | `local_queue_messages_pkey` | `(id)` | Yes | `UPDATE ... WHERE id IN (...)` |
| `local_queue_messages` | `uq_local_queue_outbox_id` | `(outbox_id)` | Yes | Idempotent publish + LEFT JOIN from `outbox_messages.id` |
| `local_queue_messages` | `ix_local_queue_state_visible` | `(state, available_at, lease_expires_at)` | Partial | Includes unbounded `published` / `dead` rows |
| `evidence_collection_runs` | `evidence_collection_runs_pkey` | `(id)` | Yes | `finalize_run()` |
| `evidence_collection_runs` | `uq_evidence_runs_idempotency_key` | `(idempotency_key)` | Yes | `claim_run()` |
| `evidence_collection_runs` | `ix_evidence_runs_incident_status` | `(incident_id, status)` | **Mismatch** | Hot lookup orders by `created_at DESC LIMIT 1`, not `status` |
| `evidence_items` | `evidence_items_pkey` | `(id)` | PK | — |
| `evidence_items` | `uq_evidence_items_dedupe_key` | `(dedupe_key)` | Yes | `upsert_item()` |
| `evidence_items` | `ix_evidence_items_incident_collected` | `(incident_id, collected_at)` | Yes | Matches `list_evidence()` (`ORDER BY collected_at ASC, id ASC`) |
| `evidence_items` | `ix_evidence_items_run_id` | `(run_id)` | Yes | `claim_run()` + investigation snapshot load |
| `evidence_items` | `ix_evidence_items_type` | `(evidence_type)` | **Unused** | Verified zero `WHERE evidence_type` queries in codebase |
| `investigation_runs` | `investigation_runs_pkey` | `(id)` | Yes | `get_run_with_report()` |
| `investigation_runs` | `uq_investigation_runs_idempotency_key` | `(idempotency_key)` | Yes | `claim_run()` |
| `investigation_runs` | `uq_investigation_runs_id_incident` | `(id, incident_id)` | FK target | Required by `fk_investigation_reports_run_incident` |
| `investigation_runs` | `ix_investigation_runs_incident_created` | `(incident_id, created_at)` | Yes | Supports `list_runs_for_incident` / `get_latest_run_with_report` (backward scan) |
| `investigation_runs` | `ix_investigation_runs_status_lease` | `(status, lease_expires_at)` | Future | Not queried yet (reserved for lease-reaper sweep) |
| `investigation_reports` | `investigation_reports_pkey` | `(id)` | PK | — |
| `investigation_reports` | `uq_investigation_reports_run_id` | `(run_id)` | Yes | `_load_report_bundle()` & `get_incident_operational_summary()` outer join |
| `investigation_reports` | `uq_investigation_reports_id_incident` | `(id, incident_id)` | FK target | Required by `fk_investigation_findings_report_incident` |
| `investigation_reports` | `ix_investigation_reports_incident_created` | `(incident_id, created_at)` | Unused | No query filters `investigation_reports` by `incident_id` directly |
| `investigation_findings` | `investigation_findings_pkey` | `(id)` | PK | — |
| `investigation_findings` | `uq_investigation_findings_report_kind_ordinal` | `(report_id, kind, ordinal)` | Yes | Matches `_load_report_bundle()` `ORDER BY kind, ordinal` |
| `investigation_findings` | `ix_investigation_findings_report_kind` | `(report_id, kind, ordinal)` | **EXACT DUPLICATE** | Identical column order to `uq_investigation_findings_report_kind_ordinal`! Pure write/storage waste |
| `investigation_findings` | `ix_investigation_findings_incident` | `(incident_id)` | FK/cascade | Good for `ON DELETE CASCADE` |

### Unindexed Foreign Keys (Cascade-Only Impact)
- `outbox_messages.incident_id` → `incidents.id` (`ON DELETE CASCADE`)
- `evidence_collection_runs.event_record_id` → `event_records.id` (`ON DELETE CASCADE`)
- `investigation_runs.evidence_run_id` → `evidence_collection_runs.id` (`ON DELETE SET NULL`)

*(Note: SentinelOps currently has zero `DELETE` endpoints/paths for incidents or events, so unindexed FK cascades have zero hot-path impact today.)*

---

## 3. Evidence-Based Index Recommendation Table

| Query | Existing Index | Bottleneck Evidence | Proposed Index | Expected Benefit |
|---|---|---|---|---|
| `list_incidents()` default sort & `get_dashboard_summary()` query #2 (`ORDER BY opened_at DESC, id DESC LIMIT ? OFFSET ?`) — `database/repository.py:199-216, 326-331` | None (`incidents` has only PK `id` and `uq_incidents_dedupe_key`) | Full sequential scan + in-memory/temp Sort of entire `incidents` table on every dashboard/list load *(static DDL proof; pending `EXPLAIN ANALYZE`)* | `ix_incidents_opened_at_id` on `incidents (opened_at DESC, id DESC)` | Eliminates Sort; index-scan `LIMIT 5–20` in `O(log N + k)` |
| `list_incidents()` filtered by `status` + default sort (`WHERE status = ? ORDER BY opened_at DESC, id DESC`) — `database/repository.py:166-170, 213` | None | Seq Scan + filter + Sort *(static DDL proof; pending `EXPLAIN ANALYZE`)* | `ix_incidents_status_opened_at_id` on `incidents (status, opened_at DESC, id DESC)` | Eliminates filter & Sort for status tabs *(defer until >5k rows)* |
| `list_incidents()` filtered by `severity` + default sort (`WHERE severity = ? ORDER BY opened_at DESC, id DESC`) — `database/repository.py:171-175, 213` | None | Seq Scan + filter + Sort *(static DDL proof; pending `EXPLAIN ANALYZE`)* | `ix_incidents_severity_opened_at_id` on `incidents (severity, opened_at DESC, id DESC)` | Eliminates filter & Sort for severity filters *(defer until >5k rows)* |
| `get_incident()` & `investigate_incident()` latest evidence run (`WHERE incident_id = ? ORDER BY created_at DESC LIMIT 1`) — `evidence/repository.py:267-272`, `investigation/service.py:106-111` | `ix_evidence_runs_incident_status (incident_id, status)` | Column mismatch: query does not filter on `status`, so PG sorts all runs per incident by `created_at DESC` *(static DDL proof)* | `ix_evidence_runs_incident_created` on `evidence_collection_runs (incident_id, created_at DESC, id DESC)` | Index-only/top-1 scan with zero sort |
| `OutboxDispatcher.dispatch_one()` hot poll (`WHERE status IN ('pending','dispatching') AND attempts < ? AND next_attempt_at <= now AND (lease_expires_at IS NULL OR lease_expires_at <= now) ORDER BY created_at LIMIT 1`) — `queue/dispatcher.py:62-108` | `ix_outbox_status_created (status, created_at)` | Index grows unboundedly with `published`/`failed` history; does not cover `next_attempt_at` or `lease_expires_at` *(static DDL proof)* | Partial index `ix_outbox_active_next_attempt` on `outbox_messages (next_attempt_at, created_at) WHERE status IN ('pending', 'dispatching')` | Tiny constant-size index proportional to active queue depth only |
| `PostgresQueue.receive()` hot poll (`WHERE state IN ('pending','retry','processing') AND ... ORDER BY available_at LIMIT 1`) — `queue/postgres.py:40-83` | `ix_local_queue_state_visible (state, available_at, lease_expires_at)` | Index retains terminal `published` and `dead` rows forever *(static DDL proof)* | Partial index `ix_local_queue_active_visible` on `local_queue_messages (available_at, lease_expires_at) WHERE state IN ('pending', 'retry', 'processing')` | Tiny constant-size index for active messages |
| `investigation_findings` writes & storage (`INSERT` inside `complete_with_report()`) — `migrations/versions/0005_investigation.py:144-146, 168-170` | `uq_investigation_findings_report_kind_ordinal` + **`ix_investigation_findings_report_kind`** | **100% exact duplicate B-tree index** on `(report_id, kind, ordinal)` — zero query benefit | **DROP** `ix_investigation_findings_report_kind` | Removes duplicate write overhead & B-tree storage cleanly |
| `evidence_items` writes (`upsert_item()`) — `migrations/versions/0004_evidence_collection.py:79` | `ix_evidence_items_type (evidence_type)` | **Zero queries** filter by `evidence_type` anywhere in codebase | **Candidate DROP** `ix_evidence_items_type` (verify no planned filter API) | Reduces per-item write cost & index size |
| `list_incidents(q=...)` leading-wildcard `ILIKE '%term%'` across 5 columns — `database/repository.py:176-186` | None | B-tree cannot accelerate leading-wildcard `ILIKE` | **Do NOT add B-tree.** Only consider `pg_trgm` GIN if real search volume >50k rows justifies extension/write cost | Avoid premature complexity & RAM cost on 1 GB free tier |

---

## 4. Write Overhead & Storage Cost Assessment

- **Current production volume:** `0` application rows (per 27 Dec 2026 backup). At `< 1,000` rows, PostgreSQL's planner will legitimately prefer Seq Scan even when secondary indexes exist — adding indexes before measuring real volume yields **negative net benefit** (extra WAL/index writes, storage on 1 GB free cap, migration maintenance).
- **Zero-risk wins (even at low volume):**
  1. Dropping exact duplicate `ix_investigation_findings_report_kind` is strictly positive at any row count.
  2. `ix_incidents_opened_at_id` and `ix_evidence_runs_incident_created` are tiny, match exact `ORDER BY` clauses, and scale cleanly.
- **Explicitly deferred (need `EXPLAIN ANALYZE` proof first):**
  - Composite `(status, opened_at DESC, id DESC)` and `(severity, opened_at DESC, id DESC)` indexes on `incidents`.
  - Partial indexes on `outbox_messages` and `local_queue_messages` (high value once workers run at sustained volume, zero value while workers are disabled on Render Free).
  - `pg_trgm` GIN index for `q` search.

---

## 5. Mandatory Gate Before P4 Implementation

1. Complete and verify Neon Free PostgreSQL 16 database continuity migration first.
2. Start a local disposable PostgreSQL `16.x` container (Docker Desktop).
3. Seed representative synthetic data (e.g., `10,000` incidents, `30,000` evidence items, `10,000` outbox rows with 99% `published`).
4. Capture `EXPLAIN (ANALYZE, BUFFERS)` **before and after** each candidate index in a single Alembic migration (`0006_...`), verifying downgrade cleanly via CI (`upgrade head` → `downgrade base` → `upgrade head`).
