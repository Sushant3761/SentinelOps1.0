# SentinelOps proposed architecture

## Goal and scope

Build an independent cloud incident platform whose first release ingests AWS operational events, opens a durable incident, gathers bounded evidence, uses AI to help explain it, and presents a recommendation for a human to approve. The MVP executes one narrowly allowlisted remediation only after approval, then verifies its outcome. AI never receives direct cloud write credentials.

## Architecture

```mermaid
flowchart LR
  CW[CloudWatch alarms / EventBridge events] --> ING[Ingestion API / event adapter]
  ING --> Q[ SQS standard queue + DLQ ]
  Q --> ORCH[Incident worker / workflow]
  ORCH --> EVID[Evidence collectors: logs, metrics, recent changes]
  EVID --> DB[(PostgreSQL: incidents, evidence refs, approvals, audit)]
  ORCH --> LLM[Model gateway: constrained investigation]
  LLM --> DB
  ORCH --> UI[REST API]
  UI --> WEB[React operator console]
  WEB -->|approve / reject| UI
  UI --> APPR[Approval service]
  APPR --> ORCH
  ORCH --> EXEC[Remediation executor]
  EXEC --> AWS[AWS APIs via scoped execution role]
  EXEC --> VERIFY[Post-action verifier]
  VERIFY --> DB
  DB --> OBS[Structured logs, metrics, traces, audit export]
```

```mermaid
sequenceDiagram
  participant A as Alarm/EventBridge
  participant I as Ingestor
  participant Q as Queue
  participant W as Incident worker
  participant C as Evidence collectors
  participant M as Model gateway
  participant H as Human operator
  participant R as Remediation executor
  A->>I: signed/routed event
  I->>Q: validate, normalize, enqueue (dedupe key)
  Q->>W: at-least-once delivery
  W->>C: collect bounded evidence
  C-->>W: timestamped evidence references
  W->>M: incident facts + evidence (untrusted content marked)
  M-->>W: classification and cited recommendation
  W->>H: incident and proposed action
  H->>W: approve / reject
  W->>R: approved action + immutable params hash
  R->>R: revalidate policy, scope, expiry, idempotency
  R-->>W: result
  W->>W: independently verify post-condition
```

## Component boundaries and decisions

- **Ingestion:** a small authenticated adapter validates and normalizes provider events. SQS with a DLQ gives retry isolation and absorbs bursts; consumers must be idempotent because delivery is at least once.
- **Workflow:** begin with a modular Python service and a durable workflow engine (AWS Step Functions is reasonable for an AWS-first MVP). Model incident states explicitly: `received → investigating → awaiting_approval → executing → verifying → resolved|failed|rejected`.
- **Evidence:** deterministic, read-only collectors fetch bounded logs, alarm metrics, resource metadata and recent change events. Store evidence snapshots/references with timestamps, source, hashes and access policy. Treat log text as untrusted prompt input.
- **AI boundary:** provider-neutral model gateway accepts a typed evidence bundle and returns a schema-validated classification, summary, confidence/uncertainty, and recommendation referencing evidence IDs. No model credentials or AWS write tools are exposed to the model. Human-readable output is advice, not authorization.
- **Approval and executor:** approval is a separate authenticated API action bound to incident version, action, exact parameters, expiration and approver. Executor independently checks an action registry and IAM scope; use a distinct role/account boundary where practical. MVP must require approval for every write. Use idempotency keys and record the cloud request/result.
- **Persistence:** use PostgreSQL for relational incident lifecycle, approvals, and audit queries, with append-only audit rows and migrations. Store large/raw evidence in encrypted object storage and retain references/hashes in the database. Avoid adding a vector database until retrieval needs are demonstrated.
- **API/UI:** versioned REST API with OpenAPI, explicit authorization and role checks. React operator console supports incident timeline, evidence, recommendation, approve/reject, execution status and audit history. Do not build voice, Telegram or automatic contracts in MVP.
- **Operations:** structured JSON logs with correlation IDs, metrics for queue age, investigation latency, model errors, approval wait and remediation outcomes; traces across queue/workflow/API. Redact credentials and sensitive log fields. Define retention, backup, recovery and cost alarms.

## Data model (initial)

`Incident(id, source, source_event_id, dedupe_key, account_id, region, resource_ref, severity, status, version, opened_at, updated_at)`; `Evidence(id, incident_id, kind, source, observed_at, object_ref, content_hash, redaction_state)`; `Investigation(id, incident_id, model_id, prompt_version, result_json, created_at)`; `Recommendation(id, incident_id, action_type, parameters_json, evidence_ids, risk, status)`; `Approval(id, recommendation_id, approver_id, decision, params_hash, incident_version, expires_at, decided_at)`; `Execution(id, approval_id, idempotency_key, cloud_request_id, state, started_at, finished_at, result)`; `AuditEvent(id, incident_id, actor, action, occurred_at, correlation_id, payload_hash, payload_ref)`.

## Security properties

Authenticate ingestion and users; authorize every incident and approval operation; encrypt transport and stored data; use secrets manager/KMS; deploy separate read-only investigation and narrowly scoped execution roles; deny wildcard writes; require approval and revalidation at execution time; constrain resource/account/region; rate-limit APIs; audit all decisions and provider calls. Do not treat a hash alone as tamper-proof audit storage: protect append-only audit records with restricted roles and backups, and consider external immutable retention only after requirements justify it.

## MVP recommendation

One AWS account and region, CloudWatch alarm ingestion, SQS/DLQ, a durable incident workflow, deterministic evidence collection for one alarm family, AI-assisted structured summary/recommendation, React incident timeline, PostgreSQL persistence, human approve/reject, and one reversible, allowlisted remediation (for example restoring a known ECS desired count) with dry-run, scoped IAM and explicit post-condition verification. Start in simulation/read-only mode; enable actual writes only in an isolated demo account after safety criteria pass. Keep existing Beacon implementation as reference/provenance material, not as the new system's presumed foundation.

This architecture is a proposal, not a description of complete current functionality. Phase 1 (CloudWatch event validation/normalization) and the core of Phase 2 (PostgreSQL persistence, transactional outbox, durable local queue, dispatcher, worker, and SQS adapter) are implemented under `sentinelops/` — see [INGESTION_DESIGN.md](INGESTION_DESIGN.md), [PERSISTENCE_DESIGN.md](PERSISTENCE_DESIGN.md), and [QUEUE_DESIGN.md](QUEUE_DESIGN.md). Evidence collection, AI investigation, approvals, remediation execution, verification, and the operator dashboard remain proposed. Technology choices should be revisited against learning goals and deployment budget; a single modular service is preferable to premature microservices.
