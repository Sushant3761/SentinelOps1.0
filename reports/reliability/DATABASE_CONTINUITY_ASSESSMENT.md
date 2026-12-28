# SentinelOps1.0 — Database Continuity Assessment

- **Audit Date:** 28 December 2026
- **Repository:** `Sushant3761/SentinelOps1.0` (`origin/main` commit `1209324`, merged PR #8)
- **Current Provider:** Render PostgreSQL Free (`sentinelops1-db`)
- **Expected Expiry Date:** **26 January 2027** (**29 days remaining** as of 28 December 2026; 14-day upgrade grace period before permanent deletion)
- **Budget Constraint:** ₹0/month
- **Mode:** Strictly read-only assessment — **no database provisioned, no `DATABASE_URL` changed, no production DB connection opened**

---

## 1. Executive Summary

SentinelOps1.0's current Render PostgreSQL Free database expires **30 days after creation (26 January 2027)** and enters a **14-day grace period** before Render permanently deletes the instance and all data. A local backup archive (`sentinelops1-pg16.16-20261227-171642.dump`) exists, its SHA-256 checksum matches independently (`F1F2BC63733FCB651A9E31115773B39E8774A7B1963522C42DC0F79746CA3B8D`), and an isolated PostgreSQL `16.16` restore test already confirmed all `11/11` tables and Alembic revision `0005_investigation` recover cleanly.

**Recommended continuity strategy:** Migrate to **Neon Free** selecting **PostgreSQL 16** (explicitly override Neon's PG 18 default) in the **same AWS region as the Render web service** (confirm Render region in dashboard before provisioning), using the **direct (unpooled)** connection string for Alembic migrations / `pg_restore` / `pg_dump` and evaluating direct vs. `-pooler` for runtime carefully (see Section 5 — **critical `statement_timeout` incompatibility** on Neon PgBouncer transaction pooling).

---

## 2. Current Database Configuration (Verified from Code & Records)

| Parameter | Value / Behavior | Evidence / Source |
|---|---|---|
| **Provider & Plan** | Render PostgreSQL Free | `docs/PRODUCTION_VERIFICATION.md`, `SENTINELOPS_FULL_APPLICATION_GAP_ANALYSIS.md` |
| **Region** | **UNKNOWN (not recorded in repo)** | Confirm Render Web Service + DB region in Render Dashboard before picking target region |
| **PostgreSQL Version** | `16.16 (Debian 16.16-1.pgdg12+1)` | Source header recorded in `BACKUP_VERIFICATION_REPORT.md` |
| **Connection Limit (Render Free)** | `100` max connections | Render Free PostgreSQL documentation (verified 28 Dec 2026) |
| **Storage Cap (Render Free)** | `1 GB`, no automated backups, no managed pooling | Render Free PostgreSQL documentation (verified 28 Dec 2026) |
| **Current DB Size & Live Row Counts** | **NOT VERIFIED LIVE** (read-only query not run against prod) | Backup contained `1` row in `alembic_version` (`0005_investigation`) and `0` rows across 10 app tables |
| **URL Normalization** | `SENTINELOPS_DATABASE_URL` > `DATABASE_URL` > `SENTINELOPS_DB_*`; normalizes `postgres://` and `postgresql://` → `postgresql+psycopg://` | `sentinelops/database/settings.py:54-94, 125-171` |
| **URL Query Params** | Preserves extra query params (e.g., `channel_binding=require`); rejects conflicting `sslmode` values | `sentinelops/database/settings.py:74-93` |
| **SSL Configuration** | Validates `disable|allow|prefer|require|verify-ca|verify-full`; **does not force `sslmode=require` in production if omitted from URL** | `sentinelops/database/settings.py:10, 44-51, 86-90` |
| **Pool Defaults** | `pool_size=5`, `max_overflow=5` (up to `10` conns/process), `pool_timeout=30s`, `pool_recycle=1800s`, `pool_pre_ping=True` | `sentinelops/database/settings.py:105-110`, `sentinelops/database/session.py:44-54` |
| **Timeouts** | `connect_timeout=10s`, `statement_timeout_ms=None` (when set, passes `connect_args["options"] = "-c statement_timeout=..."`) | `sentinelops/database/session.py:33-39` |
| **Alembic Head** | Single head: `0005_investigation` (`0001_initial` → `0005_investigation`, 11 tables total) | `sentinelops/migrations/versions/`, `sentinelops/migrations/env.py` |
| **Alembic Pooling & `%` Escaping** | Uses `pool.NullPool` and escapes `%` → `%%` for ConfigParser safety | `sentinelops/migrations/env.py:8, 20-21` |

### Read-Only Diagnostic Queries to Run (With Approval, Before Migration)

Before cutover, run these read-only commands against the source DB (via Render shell or `psql` with read-only intent — **never print `DATABASE_URL` or passwords**):

```sql
SELECT version();
SELECT current_setting('TimeZone'), current_setting('max_connections');
SELECT pg_size_pretty(pg_database_size(current_database())) AS db_size;
SELECT version_num FROM public.alembic_version;
SELECT table_name, (xpath('/row/cnt/text()', query_to_xml(format('SELECT count(*) AS cnt FROM %I.%I', table_schema, table_name), false, true, '')))[1]::text::int AS row_count
FROM information_schema.tables
WHERE table_schema = 'public'
ORDER BY table_name;
```

---

## 3. Independent Backup Verification Findings

Directory inspected (read-only): `C:\Users\singh\SentinelOps-Backups\`

| File | Size (bytes) | Last Modified (local) | Notes |
|---|---:|---|---|
| `sentinelops1-pg16.16-20261227-171642.dump` | `37,107` | `2026-12-27 17:16:54` | Primary PG `16.16` `CUSTOM` archive (`gzip`, dump v`1.15-0`, `79` TOC entries) |
| `sentinelops1-pg16.16-20261227-171642.dump.sha256` | `109` | `2026-12-27 17:17:32` | Records `F1F2BC63733FCB651A9E31115773B39E8774A7B1963522C42DC0F79746CA3B8D` |
| `sentinelops1-20261227-171108.dump` | `48,744` | `2026-12-27 17:11:20` | Earlier archive (SHA-256 recorded: `0AE25D875AEFED5AD0981D55EB6B6EA95DB2C9F6A4CD56B7DC6FC184378A35A3`) |
| `sentinelops1-20261227-171108.dump.sha256` | `101` | `2026-12-27 17:13:34` | Checksum for earlier archive |
| `BACKUP_VERIFICATION_REPORT.md` | `5,053` | `2026-12-27 17:25:43` | Isolated restore test report |

### Independent Re-Verification Performed (28 December 2026)

- **SHA-256 re-hash (`Get-FileHash -Algorithm SHA256`):**
  `F1F2BC63733FCB651A9E31115773B39E8774A7B1963522C42DC0F79746CA3B8D` — **EXACT MATCH** to both `.sha256` file and previously reported hash.
- **Local `pg_restore` / Docker check:** `pg_restore` is not installed on host PATH, and Docker Desktop daemon is stopped (`npipe:////./pipe/docker_engine` unavailable), so a second restore test was **not** re-executed today.
- **Review of `BACKUP_VERIFICATION_REPORT.md`:**
  - Confirmed isolated `postgres:16.16-alpine` restore with `NetworkMode=none`, `tmpfs`, read-only `/backups`, exit code `0`, `11/11` tables present, `alembic_version = 0005_investigation`, `10` application tables empty (`0` rows).
  - **Sufficiency gap for migration:**
    1. **Source-to-restore row-count equality is `NOT VERIFIED`** — live production row counts were not snapshotted at backup time.
    2. **Non-empty-data recovery is `NOT VERIFIED`** — zero application rows existed at backup time, so FK ordering, JSONB payloads, constraints under data load, and sequence/timestamp fidelity are untested against real data.
    3. **Backup freshness:** Taken `2026-12-27 11:46:42 UTC`; take a **fresh final pre-cutover `pg_dump`** immediately before migrating so any events ingested after 27 December are captured.
    4. **Off-machine backup copy is `NOT VERIFIED`** — only stored on this single Windows machine (outside OneDrive repo, good for avoiding accidental commit, but single-device loss risk). Keep an encrypted second copy off-device once production holds real data.

---

## 4. Free-Tier PostgreSQL Migration Comparison (₹0/month)

*Specs verified via web search on 28 December 2026. Re-confirm provider pricing/limits pages immediately before provisioning.*

| Dimension | Render Free (Current) | Neon Free *(Recommended)* | Aiven Free | Supabase Free |
|---|---|---|---|---|
| **Price** | ₹0/mo ($0) | **₹0/mo ($0)** | ₹0/mo ($0) | ₹0/mo ($0) |
| **Expiration** | **30 days (26 Jan 2027)** + 14-day deletion grace | **None** | **None** | **None** |
| **PostgreSQL Compatibility** | PG `16.16` | **PG 14–19 (18 default; PG 16 selectable)** | Standard managed PG | Standard managed PG |
| **Regions** | Confirm current Render region | AWS `us-east-1`, `us-east-2`, `us-west-2`, `eu-central-1`, `ap-southeast-1` | Multi-cloud selectable | Multi-region AWS |
| **Storage Cap** | 1 GB | **1 GB / project** | 1 GB | 500 MB (2 GB disk frame) |
| **Compute / Sleep Policy** | Always on until 30-day expiry | Scales to zero after **5 min** idle; **auto-wakes** on next query (~1–2s) | May power off after prolonged inactivity (**manual restart**) | **Pauses after 7 days** inactivity (**manual resume**) |
| **Compute Allowance** | 30-day limit | **100 CU-hours/mo** (up to 2 CU; 5 GB public egress/mo; 10 branches) | 1 vCPU, 1 GB RAM single node | Shared free tier |
| **Connection Pooling** | None built-in | **Built-in PgBouncer** (`-pooler` hostname, transaction mode, PG 1.22+ protocol prepared statements) | Limited (20 `max_connections`) | Supavisor available |
| **Connection Limits** | 100 | ~104 direct at 0.25 CU (higher with autoscale); thousands pooled | **20 max** | Low free-tier cap |
| **SSL** | `sslmode=require` | **`sslmode=require`** (+ optional `channel_binding=require`) | `sslmode=require` | `sslmode=require` |
| **Backups / Export** | None automated; manual `pg_dump` | Branching / PITR window + manual `pg_dump` (unpooled URL) | Automated single-node backups + manual `pg_dump` | **None automated**; manual `pg_dump` |
| **Operational Reliability** | Hard-deleted after 44 days | High for portfolio traffic; auto-wake eliminates manual resume risk | Moderate (manual wake risk) | Low for 2-mo unattended window (7-day pause) |
| **Migration Complexity** | N/A | **Low** (`pg_restore --no-owner --no-privileges` to unpooled URL, PG 16) | Low–Med | Low–Med |

---

## 5. Critical Neon Compatibility Check (SentinelOps Codebase)

1. **PgBouncer startup `options` incompatibility (HIGH):**
   - `sentinelops/database/session.py:36-37` passes `connect_args["options"] = f"-c statement_timeout={statement_timeout_ms}"` whenever `SENTINELOPS_DB_STATEMENT_TIMEOUT_MS` is set.
   - Neon's `-pooler` endpoint (PgBouncer transaction mode) **rejects** `statement_timeout` as a startup parameter with `FATAL: unsupported startup parameter in options: statement_timeout`.
   - **Mitigation:** Leave `SENTINELOPS_DB_STATEMENT_TIMEOUT_MS` **unset** when using a `-pooler` URL, OR apply role-level timeout via unpooled URL (`ALTER ROLE <role> SET statement_timeout = '10s';`), OR update `session.py` in a future approved patch to apply `SET statement_timeout` post-connect / per-transaction rather than startup `options`.
2. **`psycopg3` prepared statements on Neon `-pooler`:**
   - Neon runs PgBouncer `1.22.0+` supporting protocol-level prepared statements safely in transaction mode. SentinelOps uses SQLAlchemy parameterized queries (zero manual `PREPARE`/`DEALLOCATE` statements found).
   - If pool-cycling errors ever appear in testing, pass `prepare_threshold=None` as a fallback.
3. **`channel_binding=require` query parameter:**
   - Neon connection strings may include `sslmode=require&channel_binding=require`. `sentinelops/database/settings.py:86-93` preserves unknown query parameters cleanly. **Verify live with `psycopg 3.3.10`** during cutover smoke test.
4. **PostgreSQL major version:**
   - Neon defaults new projects to **PostgreSQL 18**. **Explicitly select PostgreSQL 16** when creating the project to match Render (`16.16`), CI (`postgres:16.9-alpine`), and the existing `16.16` backup archive.
5. **Direct vs. Pooled URL for tools & app:**
   - Always use the **direct (unpooled)** URL for `pg_dump`, `pg_restore`, and `alembic upgrade head`.
   - For SentinelOps's current single-container FastAPI deployment on Render Free (no workers deployed, tiny traffic, `pool_size=2, max_overflow=2`), **direct** connection avoids all PgBouncer quirks and fits comfortably inside Neon's ~104 direct connection limit. Use `-pooler` only if adding multiple processes/serverless callers later.
6. **Cold-start wake latency:**
   - Neon suspends after 5 minutes idle and wakes in ~1–2s. With `SENTINELOPS_DB_CONNECT_TIMEOUT=15` (currently defaults to `10s`), Render cold-start + Neon wake will stay safely below timeout.

---

## 6. Recommended Continuity Strategy, Cutover Sequence & Rollback Plan

### Target Timeline (Before 26 January 2027)

- **Now – 5 Jan 2027 (Week 1):** Confirm Render region, run read-only source DB diagnostics, approve Neon Free provisioning (PG 16, nearest matching AWS region).
- **By 10 Jan 2027 (Week 2):** Execute cutover dry-run into a fresh Neon database, verify schema + row counts + Alembic head + local smoke test against Neon URL (read-only), then cut over Render `DATABASE_URL` during a planned low-traffic window.
- **10 Jan – 26 Jan 2027:** Keep Render PostgreSQL Free **alive and untouched** as rollback safety net while verifying stability, `/health/ready`, and backup freshness. Do **not** delete Render DB early.

### Safe Cutover Runbook (Requires Explicit Approval Before Executing)

1. Confirm Render Web Service region and check current `alembic_version`, DB size, and exact row counts across all 11 tables (read-only).
2. Take a fresh `pg_dump -Fc --no-owner --no-privileges` from Render DB into `C:\Users\singh\SentinelOps-Backups\` and generate `.sha256`.
3. Provision Neon Free (**PostgreSQL 16**, matching region, no credit card attached unless required).
4. Restore archive into Neon **unpooled** URL using matching PG `16` client (`pg_restore --exit-on-error --no-owner --no-privileges --dbname="<neon-direct-url>" <dump>`).
5. Verify on Neon: all `11/11` tables present, `alembic_version = 0005_investigation`, row counts match source snapshot exactly, indexes/constraints present.
6. Set `SENTINELOPS_DB_POOL_SIZE=2`, `SENTINELOPS_DB_MAX_OVERFLOW=2`, `SENTINELOPS_DB_CONNECT_TIMEOUT=15`, `SENTINELOPS_DB_SSLMODE=require`, and keep `SENTINELOPS_DB_STATEMENT_TIMEOUT_MS` unset (if using `-pooler`).
7. Update Render Web Service `DATABASE_URL` to Neon URL (preferring direct initially, or `-pooler` after compatibility test) and trigger redeploy.
8. Verify post-cutover: `/health/live` (`200`), `/health/ready` (`200`), `/api/system/capabilities` (`200`), unauthenticated `/api/v1/incidents` (`401`), and authenticated read of empty/existing records (`200`/`404`).

### Rollback Plan

- **Before 26 January 2027 (zero writes occurred post-cutover):** Revert Render `DATABASE_URL` to the untouched Render PostgreSQL Free URL → redeploy → verify `/health/ready` returns `200`. Recovery time: **< 5 minutes**.
- **If writes occurred after cutover:** Take a `pg_dump` of Neon first so no new records are lost, then revert/reconcile before switching back.
- **After 26 January 2027 (Render Free expired):** Re-restore latest verified encrypted `.dump` archive to a new free PG instance (Neon/Aiven/Supabase).

---

## 7. Risks & Unresolved Questions

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| Missing 26 Jan 2027 expiry (permanent deletion ~9 Feb 2027) | Low (if acted on now) | High | Complete Neon migration ≥ 2 weeks before expiry |
| Render ↔ Neon cross-region latency | Medium | Medium | Match AWS region (`us-west-2` / `us-east-1` / `ap-southeast-1`) to Render Web Service region |
| PG 18 default accidentally selected on Neon | Medium | Medium | Explicitly choose PG `16` during Neon project creation |
| `statement_timeout` startup error on Neon `-pooler` | High (if env var set) | High (app fails to connect) | Do not set `SENTINELOPS_DB_STATEMENT_TIMEOUT_MS` with `-pooler`, or use direct URL |
| Single-machine backup loss | Low | Medium | Copy encrypted backup archive to a second secure location (never Git) |
| Unknown live prod DB size / row counts / region | High (not yet checked) | Low | Run read-only diagnostic queries + check Render Dashboard before cutover |
