# Security Policy

## Current Security Posture

SentinelOps (Phases 1–4) is a **local-development / pre-production** platform:

- HTTP endpoints currently have **no authentication, RBAC, TLS termination, or rate limiting**. Do **not** expose the API directly to the public internet or untrusted networks.
- External backends (`SENTINELOPS_EVIDENCE_BACKEND` and `SENTINELOPS_INVESTIGATION_BACKEND`) default to `disabled`.
- Evidence collectors are read-only and enforce size/timeout limits and payload sanitization.
- Investigation reports enforce strict `extra="forbid"` schemas, `UNTRUSTED_DATA_ONLY` prompt isolation, incident-scoped evidence-ID grounding, and `read_only: Literal[True]` on diagnostic next steps.

## Secrets & Test Databases

- Never commit `.env` files, passwords, AWS access keys, tokens, or live connection strings.
- Supply all database and optional AWS settings through environment variables or a secrets manager.
- Integration tests require `SENTINELOPS_TEST_DATABASE_URL` to reference a database whose name contains `test` because fixtures drop and recreate all SentinelOps tables.

## Reporting a Vulnerability

If you discover a security vulnerability in SentinelOps, please do **not** open a public issue with exploit details, credentials, or sensitive payloads.

Instead, report it privately through GitHub Security Advisories for `https://github.com/Sushant3761/SentinelOps` (or contact the repository maintainer directly via GitHub). Include:

- A concise description of the vulnerability and affected files
- Steps or a minimal test case to reproduce the issue
- Potential impact and any suggested remediation

We will acknowledge receipt and work to triage and remediate confirmed issues promptly.
