# Contributing to SentinelOps

Thank you for contributing to SentinelOps.

## Scope & Design Principles

- Keep runtime changes isolated under `sentinelops/` and documentation under `docs/`.
- Default external cloud and model provider backends to `disabled` so tests and local runs require zero live credentials.
- Never hold PostgreSQL row locks or transactions across external network I/O (AWS APIs or model gateways).
- Use PostgreSQL `func.now()` for lease acquisition, expiry, and retry scheduling.
- Do not weaken assertions, remove constraints, or bypass grounding/sanitization checks to make tests pass.
- Preserve existing attribution in `LICENSE` and `NOTICE`.

## Local Development Setup

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r sentinelops\requirements-dev.txt
.venv\Scripts\python.exe -m pip install --no-deps -e .
```

Use `.env.example` as a template for local environment variables. Do not commit `.env` files, credentials, or real database URLs.

## Verification Checklist

Run these checks before opening a pull request:

```powershell
.venv\Scripts\python.exe -m compileall -q sentinelops
.venv\Scripts\python.exe -m alembic -c sentinelops\alembic.ini heads
.venv\Scripts\python.exe -m pytest sentinelops\tests
```

For PostgreSQL integration tests, configure `SENTINELOPS_TEST_DATABASE_URL` to point **only** to a dedicated local test database whose name contains `test` (such as `sentinelops_test`). Integration test fixtures drop and recreate all SentinelOps tables.

## Database Migrations

- Keep migrations linear and additive under `sentinelops/migrations/versions/`.
- Never rewrite previously applied migrations (`0001`–`0005`).
- Test `upgrade head`, `downgrade`, and `upgrade head` strictly against the isolated `sentinelops_test` database.
- Do not run migrations against shared or production databases from local test scripts.

## Pull Requests

- Keep changes focused and well-scoped.
- Describe what changed, what was tested (including whether AWS/LLM calls were mocked), and any remaining limitations.
