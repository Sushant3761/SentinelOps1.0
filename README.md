# SentinelOps

**SentinelOps is an AI-assisted cloud incident detection, investigation, and controlled remediation platform.**

![Python](https://img.shields.io/badge/python-3.12%2B-3776ab)
![License](https://img.shields.io/badge/license-MIT-blue)
![Status](https://img.shields.io/badge/status-Phase%201--4%20(local%20%2F%20mocked%20providers)-amber)

Repository: `https://github.com/Sushant3761/SentinelOps`

SentinelOps is designed to ingest cloud operational events, persist durable incident state, gather bounded read-only evidence, produce grounded AI-assisted investigation reports, require explicit human approval before any write action, execute narrowly allowlisted remediations, and verify post-action recovery.

> **Project status:** Phases 1–4 are implemented in this standalone repository under `sentinelops/` at Alembic migration head `0005_investigation`:
> - **Phase 1 — Ingestion contracts & API:** CloudWatch alarm validation/normalization and `POST /api/v1/events/cloudwatch`.
> - **Phase 2 — Persistence, outbox & queue:** PostgreSQL models, migrations `0001`–`0003`, transactional outbox, `OutboxDispatcher`, durable `PostgresQueue`, lease/clock-skew safety, `EventWorker`, and `SQSQueue` adapter (mocked tests only).
> - **Phase 3 — Read-only evidence collection:** Migration `0004_evidence_collection`, collector registry, sanitizer, three AWS CloudWatch collectors (mocked tests only; `SENTINELOPS_EVIDENCE_BACKEND` defaults to `disabled`), read-only incident/evidence endpoints, and `/health`, `/health/live`, `/health/ready`.
> - **Phase 4 — Investigation foundation:** Migration `0005_investigation`, strict Pydantic report schema (`extra="forbid"`), prompt-injection isolation, deterministic evidence-ID grounding, `DeterministicFakeGateway` (`SENTINELOPS_INVESTIGATION_BACKEND` defaults to `disabled`), `InvestigationService` (two-short-TX design; does **not** mutate `incidents.status`), worker integration, and read-only investigation endpoints.
>
> Live AWS CloudWatch/SQS calls, live LLM provider adapters, authentication/RBAC, human approval workflows, automated remediation, and operator UI are **not implemented yet**.

---

## Architecture

### Implemented (Phases 1–4, under `sentinelops/`)

```mermaid
flowchart LR
  CW[CloudWatch Alarm Event] --> API[FastAPI API]
  API --> NORM[Validation & Normalization]
  NORM --> TX1[(PostgreSQL TX)]
  TX1 --> INC[incidents]
  TX1 --> EVT[event_records]
  TX1 --> OUT[outbox_messages]
  OUT --> DISP[OutboxDispatcher]
  DISP -->|postgres backend| LQ[(local_queue_messages)]
  DISP -->|sqs backend| SQS[AWS SQS + DLQ]
  LQ --> WORK[EventWorker]
  SQS --> WORK
  WORK --> EV[EvidenceCollectionService]
  EV --> EVDB[(evidence_collection_runs & evidence_items)]
  WORK --> INV[InvestigationService]
  INV --> INVDB[(investigation_runs, reports & findings)]
  TX1 --> AUD[(audit_events)]
  EV --> AUD
  INV --> AUD
```

- **At-least-once delivery:** The ingestion API commits `Incident`, `EventRecord`, and `OutboxMessage` atomically. `OutboxDispatcher` publishes outside the DB transaction using lease ownership and `FOR UPDATE SKIP LOCKED`.
- **Idempotency:** SHA-256 deduplication and idempotency keys enforced by PostgreSQL unique constraints (`uq_incidents_dedupe_key`, `uq_event_records_dedupe_key`, `uq_local_queue_outbox_id`, `uq_evidence_runs_idempotency_key`, `uq_evidence_items_dedupe_key`, `uq_investigation_runs_idempotency_key`).
- **PostgreSQL clock & lease safety:** `PostgresQueue`, `OutboxDispatcher`, `EvidenceRepository`, and `InvestigationRepository` use PostgreSQL `func.now()` as the single clock for lease ownership and expiry checks, preventing clock skew and stale-worker overwrites.
- **No DB locks across external I/O:** Both `EvidenceCollectionService` and `InvestigationService` split persistence into short claim and finalize transactions around external collector or model gateway calls.
- **Non-mutating Phase 4 status contract:** Phase 3 manages `incidents.status` (`received` → `collecting_evidence` → `evidence_ready` / `evidence_partial` / `evidence_failed` / `evidence_unsupported`). Phase 4 leaves `incidents.status` unchanged and tracks investigation state on `investigation_runs.status`.

### Planned (Phases 5+, not implemented)

See [docs/PROPOSED_ARCHITECTURE.md](docs/PROPOSED_ARCHITECTURE.md) for the target design covering live LLM provider adapters, authentication/RBAC, human approval workflows, scoped remediation execution, post-action verification, and an operator console.

---

## Implemented vs. Planned Status

| Component | Location | Status |
|---|---|---|
| CloudWatch alarm validation & normalization | `sentinelops/ingestion/` | **Implemented** |
| Ingestion, health & read-only API (`POST /api/v1/events/cloudwatch`, `GET /health*`, `GET /api/v1/incidents/{id}`, `.../evidence`, `.../investigations`, `.../investigation`, `GET /api/v1/investigations/{run_id}`) | `sentinelops/ingestion/api.py` | **Implemented** (no auth/RBAC/rate limiting) |
| PostgreSQL models, session helpers & repository | `sentinelops/database/` | **Implemented** |
| Alembic migrations (`0001_initial` – `0005_investigation`) | `sentinelops/migrations/` | **Implemented** (head: `0005_investigation`) |
| Transactional outbox & `OutboxDispatcher` | `sentinelops/queue/dispatcher.py` | **Implemented** |
| Durable local queue (`PostgresQueue`) | `sentinelops/queue/postgres.py` | **Implemented** |
| AWS SQS adapter (`SQSQueue`) | `sentinelops/queue/sqs.py` | **Implemented — mocked unit tests only** (no live AWS test) |
| Worker (`EventWorker`) with optional Phase 3 & Phase 4 stages | `sentinelops/worker.py` | **Implemented** |
| Evidence contracts, static allowlist registry & sanitizer | `sentinelops/evidence/` | **Implemented** |
| AWS CloudWatch collectors (`alarm_metadata`, `metric_observations`, `alarm_history`) | `sentinelops/evidence/collectors/` | **Implemented — mocked tests only** (default `disabled`; no live AWS test) |
| Investigation contracts, prompt builder, grounding validator & `DeterministicFakeGateway` | `sentinelops/investigation/` | **Implemented** (default `disabled`; only `disabled` and `fake` backends) |
| Live AWS CloudWatch / SQS integration verification | — | Planned |
| Live LLM provider adapter (behind `ModelGateway`) | — | Planned |
| Manual investigation trigger (`POST /api/v1/incidents/{id}/investigations`) | — | Planned (currently returns `405`) |
| API authentication, RBAC, TLS & rate limiting | — | Planned |
| Human approval service & controlled remediation | — | Planned |
| Post-action verification & operator dashboard | — | Planned |

---

## Technology Stack

- **Language:** Python 3.12+
- **API & Validation:** FastAPI `0.115.12`, Pydantic `2.11.5`, Uvicorn `0.34.3`
- **Persistence & Migrations:** PostgreSQL `16.9` (Docker Compose), SQLAlchemy `2.0.41`, Alembic `1.16.1`, psycopg `3.3.10`
- **AWS SDK (lazy import):** `boto3` `1.43.97` (for SQS and CloudWatch adapters when enabled)
- **Testing:** pytest `8.4.0`, httpx `0.28.1`

Runtime and development dependencies are specified in `pyproject.toml`, `sentinelops/requirements.txt`, and `sentinelops/requirements-dev.txt`.

---

## Local Setup (PowerShell)

1. Create a virtual environment and install development dependencies:

   ```powershell
   python -m venv .venv
   .venv\Scripts\python.exe -m pip install -r sentinelops\requirements-dev.txt
   .venv\Scripts\python.exe -m pip install --no-deps -e .
   ```

2. Copy `.env.example` as a reference and set required local environment variables in your shell session (never commit `.env` or credentials):

   ```powershell
   $env:SENTINELOPS_DB_HOST = "127.0.0.1"
   $env:SENTINELOPS_DB_PORT = "5432"
   $env:SENTINELOPS_DB_NAME = "sentinelops"
   $env:SENTINELOPS_DB_USER = "sentinelops"
   # Set SENTINELOPS_DB_PASSWORD in your local shell session (do not commit)
   ```

3. Start PostgreSQL using an isolated Docker Compose project name so it does not collide with any other local stacks or volumes:

   ```powershell
   docker compose -p sentinelops1 -f sentinelops\docker-compose.yml up -d
   ```

4. Apply migrations to your local development database (never run against an unintended database):

   ```powershell
   .venv\Scripts\python.exe -m alembic -c sentinelops\alembic.ini upgrade head
   ```

5. Run the API, dispatcher, and worker in separate terminals:

   ```powershell
   .venv\Scripts\python.exe -m uvicorn sentinelops.main:app --reload
   .venv\Scripts\python.exe -m sentinelops.queue.dispatcher_cli
   .venv\Scripts\python.exe -m sentinelops.worker
   ```

   Both `SENTINELOPS_EVIDENCE_BACKEND` and `SENTINELOPS_INVESTIGATION_BACKEND` default to `disabled` so the worker runs safely with zero external cloud or LLM calls unless explicitly configured.

6. Optional: submit the sample CloudWatch alarm fixture:

   ```powershell
   Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/v1/events/cloudwatch `
     -ContentType "application/json" `
     -InFile sentinelops\tests\fixtures\cloudwatch_alarm.json
   ```

---

## Testing

Unit tests run without PostgreSQL:

```powershell
.venv\Scripts\python.exe -m pytest sentinelops\tests
```

To run the full suite including PostgreSQL integration tests (`test_persistence.py`, `test_evidence_persistence.py`, `test_investigation_persistence.py`), point `SENTINELOPS_TEST_DATABASE_URL` exclusively at a **dedicated local test database** whose name contains `test` (for example `sentinelops_test`):

```powershell
# Example format (supply your local test credentials securely; never commit them):
# $env:SENTINELOPS_TEST_DATABASE_URL = "postgresql+psycopg://<user>:<password>@127.0.0.1:5432/sentinelops_test"
.venv\Scripts\python.exe -m pytest sentinelops\tests
```

> **Safety warning:** The integration test `database` fixture drops and recreates all SentinelOps tables. Never point `SENTINELOPS_TEST_DATABASE_URL` at a development, staging, or production database, and do not run `docker compose down -v` against a database you need to keep.

**Mocked vs. real AWS/LLM tests:** Collector and SQS tests use deterministic local mocks, and Phase 4 tests use `DeterministicFakeGateway`. Passing them does **not** verify live AWS CloudWatch, AWS SQS, IAM permissions, or real LLM provider behavior.

---

## Security Posture

- **Default-disabled external backends:** `SENTINELOPS_EVIDENCE_BACKEND=disabled` and `SENTINELOPS_INVESTIGATION_BACKEND=disabled` by default.
- **Read-only diagnostics only:** Evidence collectors perform read-only operations, and `DiagnosticNextStep.read_only` is locked to `Literal[True]`.
- **Prompt-injection defenses:** Evidence JSON is isolated in an explicit `UNTRUSTED_DATA_ONLY` envelope, sanitized on input and output, size-capped, and validated against strict `extra="forbid"` schemas and incident-scoped evidence IDs.
- **No auth/TLS yet:** Current HTTP endpoints have **no authentication, RBAC, TLS termination, or rate limiting** and are strictly for local development and isolated testing.
- **Secrets:** Supply all database credentials and optional AWS settings via environment variables only. See [SECURITY.md](SECURITY.md).

---

## Documentation

- [docs/ARCHITECTURE_AUDIT.md](docs/ARCHITECTURE_AUDIT.md) — Historical static audit of the original pre-extraction repository
- [docs/PROPOSED_ARCHITECTURE.md](docs/PROPOSED_ARCHITECTURE.md) — Target SentinelOps architecture
- [docs/INGESTION_DESIGN.md](docs/INGESTION_DESIGN.md) — CloudWatch ingestion API design
- [docs/PERSISTENCE_DESIGN.md](docs/PERSISTENCE_DESIGN.md) — PostgreSQL schema, idempotency, and migrations
- [docs/QUEUE_DESIGN.md](docs/QUEUE_DESIGN.md) — Transactional outbox, local queue, and SQS adapter
- [docs/EVIDENCE_COLLECTION_DESIGN.md](docs/EVIDENCE_COLLECTION_DESIGN.md) — Phase 3 evidence collection design and state transitions
- [docs/PHASE_4_INVESTIGATION_DESIGN.md](docs/PHASE_4_INVESTIGATION_DESIGN.md) — Phase 4 investigation design and implementation notes
- [CONTRIBUTING.md](CONTRIBUTING.md) — Contribution guidelines and local verification workflow
- [SECURITY.md](SECURITY.md) — Security policy and vulnerability reporting

---

## Provenance & Attribution

SentinelOps is derived from an MIT-licensed baseline originally created by **Prashant Thakur** in the **Beacon** project (`https://github.com/Prashant-thakur77/Beacon`, baseline commit `66a8ea8`). The full MIT License is preserved in [LICENSE](LICENSE), and detailed provenance is documented in [NOTICE](NOTICE).

This repository contains the extracted standalone SentinelOps codebase (`sentinelops/`), its design documentation (`docs/`), and repository configuration files. It does **not** include the legacy Beacon application directories (`src/beacon/`, `web/`, CloudFormation templates, etc.).
