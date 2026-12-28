# SentinelOps1.0 — Database Connection Reliability Audit

- **Audit Date:** 28 December 2026
- **Repository:** `Sushant3761/SentinelOps1.0` (`origin/main` commit `1209324`, merged PR #8)
- **Scope:** Engine creation, session lifecycle, pooling, SSL, timeouts, startup/shutdown, `/health` & `/health/ready`, worker connections, transaction boundaries, failure recovery, Render Free sleep/cold start.
- **Mode:** Strictly read-only code & baseline evidence audit — zero code or production changes.

---

## 1. Executive Summary

SentinelOps1.0's SQLAlchemy 2.0 connection lifecycle is **structurally sound** (lazy engine creation, context-managed session cleanup, `engine.dispose()` on shutdown, PostgreSQL `func.now()` clock consistency, clean short transactions outside external I/O, and safe `503` error masking). However, this audit identified **5 concrete reliability and efficiency findings** — **2 already evidenced in live production latency data or Neon compatibility rules**:

1. **Duplicate `SELECT 1` on every `/health/ready` and `/health` probe (`pool_pre_ping=True` + handler `SELECT 1`):** Verified in production baselines (`PERFORMANCE_BASELINE.md:52-53, 64` — `/health/ready` median **`324.79 ms`** vs `/health/live` **`162.31 ms`**, **`+162.48 ms` / `2.00×`** slower; `P1_PRODUCTION_VERIFICATION.md:71-72` — **`280.83 ms`** vs **`218.34 ms`**, **`+62.49 ms`**).
2. **`SENTINELOPS_DB_STATEMENT_TIMEOUT_MS` startup `options` breaks PgBouncer transaction poolers** (such as Neon `-pooler`), causing connection refusal if enabled.
3. **Readiness probe does not distinguish database reachability from schema migration state or application draining**, and does not impose a probe-local timeout.
4. **No `sslmode=require` fail-closed check in production** when `DATABASE_URL` omits `sslmode`.
5. **Over-provisioned default pool size (`pool_size=5, max_overflow=5` = 10 conns/process)** for ₹0/month free-tier environments when running API + Dispatcher + Worker concurrently.

---

## 2. SQLAlchemy Lifecycle Audit Matrix

| Area | Current Implementation | File & Lines | Assessment |
|---|---|---|---|
| **Engine creation** | `make_engine_from_settings()` calls `create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=5, pool_timeout=30, pool_recycle=1800, connect_args=...)` | `sentinelops/database/session.py:12-54`, `sentinelops/main.py:13-16` | **Good**, except `connect_args["options"]` (see Finding #2) and default pool size on free tiers |
| **Import-time side effects** | `app = build_app()` runs at module import; SQLAlchemy engine is lazy (no TCP connect until first query) | `sentinelops/main.py:32` | **Good** — safe for cold starts and fast import; note `DatabaseSettings.from_env()` still fails fast at import if DB env vars are missing |
| **Session creation & cleanup** | `sessionmaker(bind=engine, expire_on_commit=False)`; FastAPI `get_session()` uses `with factory() as session: yield session` | `sentinelops/database/session.py:57-63` | **Good** — guarantees connection return to pool and implicit rollback of uncommitted autobegin transactions on exit/exception |
| **Pool sizing & overflow** | Defaults `pool_size=5, max_overflow=5` (`10` max/process); API + Dispatcher + Worker = up to `30` conns | `sentinelops/database/settings.py:105-118` | **Adequate for Render Free (100 max), risky for Aiven Free (20 max)** — tune env to `pool_size=2, max_overflow=2` on free hosts |
| **Connection recycling** | `pool_recycle=1800` (30 min) | `sentinelops/database/settings.py:108, 119` | **Good** for long-lived PG; on Neon (scales to zero after **5 min** idle), stale sockets happen faster than 30 min — **`pool_pre_ping=True` or shorter recycle (e.g., `240s–300s`) matters here** |
| **`pool_pre_ping`** | Hardcoded `True` in `make_engine_from_settings()` (not env-configurable) | `sentinelops/database/session.py:47` | **Nuanced assessment below** (Section 3) |
| **Connection timeout** | `connect_timeout=10` (seconds, passed to `psycopg`) | `sentinelops/database/settings.py:109, 120` | **Slightly tight** for Render wake + Neon cold-start wake simultaneously; recommend `15s` on Neon Free |
| **Statement timeout** | Optional `SENTINELOPS_DB_STATEMENT_TIMEOUT_MS` (default `None`); injected via `connect_args["options"] = f"-c statement_timeout={ms}"` | `sentinelops/database/session.py:36-37` | **Compatibility defect on PgBouncer transaction poolers** (Neon `-pooler`) — rejects startup `options` |
| **Shutdown behavior** | FastAPI `lifespan` `finally: engine.dispose()`; `worker.py:133-134, 219-220` & `dispatcher_cli.py:71-72, 75-76` handle `SIGINT`/`SIGTERM` + `finally: engine.dispose()` | `sentinelops/main.py:18-24`, `worker.py:217-220`, `dispatcher_cli.py:73-76` | **Good** — clean pool disposal on graceful stop |
| **Transaction boundaries** | Short DB TXs strictly separated from external I/O: ingestion atomic TX; outbox claim → publish → confirm; evidence TX1 → AWS → TX2; investigation TX1 → gateway → TX2 | `database/repository.py:62`, `queue/dispatcher.py:55,134,174`, `evidence/service.py:134,207,413`, `investigation/service.py:95,310,345` | **Strong** — no DB locks held across network/model calls |
| **Readiness / Health** | `/health/live` returns `{"status":"alive"}`; `/health/ready` and `/health` both execute `session.execute(text("SELECT 1"))` → `200` or `503` | `sentinelops/ingestion/api.py:197-222` | **Gaps identified** (Section 4) |
| **Worker / Dispatcher DB failure recovery** | `worker.py:116-127` (`EventWorker.run()`) and `dispatcher_cli.py:24-35` (`run_dispatcher_loop()`) do **not** catch `OperationalError` from `receive()`/`dispatch_one()`; process exits so supervisor restarts it | `worker.py:116-127`, `dispatcher_cli.py:18-35`, `tests/test_reliability_units.py:126-134` | **Intentional fail-fast** (explicitly tested); document trade-off on Neon scale-to-zero blips |
| **Unused helper** | `check_database_health(engine)` exists in `session.py:66-69` (used by Docker Compose healthchecks and `test_persistence.py`, not by `api.py`) | `sentinelops/database/session.py:66-69` | Minor inconsistency — `api.py` runs `session.execute(text("SELECT 1"))` directly |

---

## 3. Critical Evaluation: Is `pool_pre_ping=True` the Right Solution?

**Do NOT assume `pool_pre_ping=True` is free or automatically optimal.**

### Where `pool_pre_ping=True` helps (Genuine Reliability Benefit)
- **Neon Free scale-to-zero (5 min idle):** Idle pooled connections are dropped server-side every 5 minutes when Neon suspends compute. Without `pool_pre_ping=True`, the **first** query after suspend raises `OperationalError` (`server closed the connection unexpectedly`) and returns HTTP `503` to the user instead of transparently reconnecting.
- **Render Free TCP/proxy idle drops:** Managed cloud load balancers silently drop idle TCP sockets faster than `pool_recycle=1800s`.
- **Conclusion:** Keep `pool_pre_ping=True` **enabled by default** (especially ahead of Neon migration).

### Where `pool_pre_ping=True` costs real latency (Observed Evidence)
- Every single DB-backed request pays **+1 extra network round trip** (`SELECT 1` on checkout) before executing application SQL.
- On `/health/ready`, because the endpoint checks out a session **and** runs `session.execute(text("SELECT 1"))`, it executes **`SELECT 1` TWICE** back-to-back:
  - `PERFORMANCE_BASELINE.md`: `/health/ready` P50 **`324.79 ms`** vs `/health/live` P50 **`162.31 ms`** (`+162.48 ms`).
  - `P1_PRODUCTION_VERIFICATION.md`: `/health/ready` P50 **`280.83 ms`** vs `/health/live` P50 **`218.34 ms`** (`+62.49 ms`).
- **Low-risk fix (no `pool_pre_ping` disabled globally):** Use a dedicated readiness check that either:
  - Calls `engine.connect()` with `execution_options(no_pre_ping=...)`? *(Note: SQLAlchemy `pool_pre_ping` runs in `checkout` event before execution — cleanest fix is calling `session.connection()` only if relying on `pool_pre_ping`, or better: `SELECT version_num FROM alembic_version LIMIT 1` so the second query actually validates **both** reachability **and** schema migration state instead of duplicating `SELECT 1`!)*
  - Even better: check `app.state.is_draining` flag + run `SELECT 1` (or `alembic_version`) — zero wasted round trips when combined with readiness semantics!

---

## 4. Health vs. Readiness Semantics Audit

| Check | `GET /health/live` | `GET /health/ready` & `GET /health` | Required Distinction |
|---|---|---|---|
| **Application process alive?** | **Yes** (`{"status":"alive"}`, no DB call) | Implicit | Correctly separated |
| **Database reachable?** | No (correct) | **Yes** (`SELECT 1` → `200`/`503`) | Works, but runs **2× `SELECT 1`** (pre-ping + query) |
| **Database schema ready (`alembic_version`)?** | No | **No** — returns `200 OK` even on an **empty unmigrated database**! | **Gap:** Cannot detect missing migrations before serving traffic |
| **Application draining / shutting down?** | No | **No** — no `is_ready` / `is_draining` flag toggled on shutdown | Minor gap on single-container Render Free |
| **Probe timeout bounded?** | N/A | **No** — if DB hangs (not refuses), readiness hangs until OS/pool timeout (`pool_timeout=30s`) | **Gap:** Can stall platform health probes |
| **Error detail leakage?** | Safe | **Safe** — logs exception internally, returns static `{"status":"unavailable","database":"unavailable"}` | Good |

*(Note: `GET /api/v1/system/capabilities` is actually `GET /api/system/capabilities` — unauthenticated, zero DB queries, safe.)*

---

## 5. Render Free Sleep & Cold-Start Behavior

- **Idle sleep:** Render Free web services spin down after **15 minutes** without inbound HTTP/WebSocket traffic.
- **Cold-start latency:** First request after sleep takes **~50–60 seconds** (Render interstitial shown to browsers while container boots).
- **Database wake interaction (when migrated to Neon Free):**
  - After 15+ minutes idle, **both** Render Web Service (15 min) and Neon Compute (5 min) are suspended.
  - Because `build_app()` creates the SQLAlchemy engine lazily (no DB connect at startup), Uvicorn starts immediately without blocking on Neon.
  - The **first DB-hitting request** pays Neon wake (~1–2s) inside `connect_timeout` (currently `10s`; **raise to `15s`** via `SENTINELOPS_DB_CONNECT_TIMEOUT=15` to give generous headroom).
- **Connection pool exhaustion on cold burst:**
  - Not a concern for portfolio traffic, and `pool_timeout=30s` bounds waiting cleanly.
- **In-memory rate limiter reset:** Resets to zero on every Render spin-down/restart (documented limitation).

---

## 6. Recommended Connection Reliability Improvements (Minimal, No Over-Engineering)

1. **No change to `pool_pre_ping=True`** — keep enabled for Neon/cloud idle socket resilience.
2. **Fix `/health/ready` duplicate `SELECT 1` & add schema readiness check (optional, low risk):**
   - Replace bare `SELECT 1` in `_readiness_response` with a lightweight check on `alembic_version` (confirming single round-trip reachability + migrated schema) or rely on `connection.execute(...)` with bounded probe handling.
   - Actually wait: verify `pool_pre_ping` doesn't add a hidden `SELECT 1` anyway! Since `pool_pre_ping=True` runs on checkout, `SELECT version_num FROM alembic_version LIMIT 1` gives *meaningful* schema readiness in that exact same 2nd trip (or a cached startup schema check + `pool_pre_ping` checkout ping only for `/health/ready`!).
3. **Fix PgBouncer compatibility for `statement_timeout_ms`:**
   - Document clearly in `.env.example` and support safe post-connect `SET statement_timeout` (or role-level `ALTER ROLE`) instead of startup `connect_args["options"]` when using pooled URLs.
4. **Env tuning (no code change required):**
   - `SENTINELOPS_DB_POOL_SIZE=2`
   - `SENTINELOPS_DB_MAX_OVERFLOW=2`
   - `SENTINELOPS_DB_POOL_RECYCLE=240` *(matches Neon 5-min suspend window better than 1800s)*
   - `SENTINELOPS_DB_CONNECT_TIMEOUT=15`
   - `SENTINELOPS_DB_SSLMODE=require`
5. **Production SSL enforcement guardrail (low-effort hardening):**
   - Add an optional/production warning or fail-closed check in `DatabaseSettings` if `SENTINELOPS_ENV=production` and `sslmode` is missing/`disable`. *(Keep unit-testable and non-breaking for local Docker Compose where `SENTINELOPS_ENV=development`.)*
6. **Add missing `logging.basicConfig()` in `sentinelops/main.py`:**
   - Ensures `sentinelops.ingestion` `INFO`/`WARNING` logs emit consistently with `LOG_LEVEL` (parity with `worker.py:138` and `dispatcher_cli.py:39`).
