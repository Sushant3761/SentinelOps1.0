# Security Policy

## Current Security Posture

SentinelOps includes fail-closed API security controls for deployment behind a TLS-terminating reverse proxy:

- `/api/v1/*` endpoints enforce scoped constant-time API-key authentication (`X-API-Key` or `Authorization: Bearer`) with separate `ingest` and `read` keys. Duplicate, conflicting, malformed, and non-ASCII auth headers are rejected with HTTP 401. Health endpoints (`/health`, `/health/live`, `/health/ready`) remain public.
- In `SENTINELOPS_ENV=production`, authentication cannot be disabled, both keys must be distinct and at least 32 characters, wildcard CORS (`*`) is rejected, API docs default to disabled, and HSTS is enabled. Always set `SENTINELOPS_ENV=production` explicitly in deployed environments.
- Request body size limits, security response headers (including on middleware `400`/`413`/`429` responses), and a bounded **per-process (non-distributed)** sliding-window rate limiter are enforced. TLS termination should be handled by the hosting platform or reverse proxy.
- External backends (`SENTINELOPS_EVIDENCE_BACKEND` and `SENTINELOPS_INVESTIGATION_BACKEND`) default to `disabled`.
- Evidence collectors are read-only and enforce size/timeout limits and payload sanitization.
- Investigation reports enforce strict `extra="forbid"` schemas, `UNTRUSTED_DATA_ONLY` prompt isolation, incident-scoped evidence-ID grounding, and `read_only: Literal[True]` on diagnostic next steps.

## Secrets & Test Databases

- Never commit `.env` files, passwords, AWS access keys, tokens, or live connection strings.
- Supply all database and optional AWS settings through environment variables or a secrets manager.
- Integration tests require `SENTINELOPS_TEST_DATABASE_URL` to reference a database whose name contains `test` because fixtures drop and recreate all SentinelOps tables.

## Reporting a Vulnerability

If you discover a security vulnerability in SentinelOps, please do **not** open a public issue with exploit details, credentials, or sensitive payloads.

Instead, report it privately through GitHub Security Advisories for `https://github.com/Sushant3761/SentinelOps1.0` (or contact the repository maintainer directly via GitHub). Include:

- A concise description of the vulnerability and affected files
- Steps or a minimal test case to reproduce the issue
- Potential impact and any suggested remediation

We will acknowledge receipt and work to triage and remediate confirmed issues promptly.
