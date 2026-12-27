"""Unit tests for DATABASE_URL normalization, SSL, pooling, and FastAPI lifespan."""

from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.engine import make_url

import sentinelops.database.session as session_mod
from sentinelops.config.settings import ApiSecuritySettings
from sentinelops.database.settings import (
    DatabaseConfigurationError,
    DatabaseSettings,
    normalize_database_url,
)
from sentinelops.ingestion.api import create_app


def test_normalize_database_url_converts_postgres_schemes():
    for scheme in ("postgres", "postgresql", "postgresql+psycopg"):
        raw = f"{scheme}://user:pass@db.example.com:5432/sentinelops"
        out = normalize_database_url(raw)
        parsed = make_url(out)
        assert parsed.drivername == "postgresql+psycopg"
        assert parsed.username == "user"
        assert parsed.password == "pass"
        assert parsed.host == "db.example.com"
        assert parsed.port == 5432
        assert parsed.database == "sentinelops"


def test_normalize_database_url_preserves_special_characters_and_alembic_percent():
    raw = "postgres://svc:p%40ss%2Fword%251@db.example.com/sentinelops"
    out = normalize_database_url(raw)
    parsed = make_url(out)
    assert parsed.password == "p@ss/word%1"
    # Verify Alembic ConfigParser-safe escaping preserves literal percent signs.
    escaped = out.replace("%", "%%")
    assert "%%40" in escaped


def test_normalize_database_url_sslmode_override_and_preserve():
    raw_with_ssl = "postgresql://u:p@db.example.com/app?sslmode=prefer"
    assert make_url(normalize_database_url(raw_with_ssl)).query["sslmode"] == "prefer"
    assert make_url(normalize_database_url(raw_with_ssl, sslmode="require")).query["sslmode"] == "require"
    assert make_url(normalize_database_url("postgres://u:p@db.example.com/app", sslmode="verify-full")).query["sslmode"] == "verify-full"


def test_normalize_database_url_rejects_invalid_and_hides_password():
    secret = "SuperSecretToken98765"
    with pytest.raises(DatabaseConfigurationError) as exc_scheme:
        normalize_database_url(f"sqlite:///{secret}.db")
    assert secret not in str(exc_scheme.value)

    with pytest.raises(DatabaseConfigurationError) as exc_bad:
        normalize_database_url(f"not-a-url://{secret}")
    assert secret not in str(exc_bad.value)

    with pytest.raises(DatabaseConfigurationError):
        normalize_database_url("postgresql://u:p@/app")

    with pytest.raises(DatabaseConfigurationError):
        normalize_database_url("postgresql://u:p@db.example.com/")

    with pytest.raises(DatabaseConfigurationError):
        normalize_database_url("postgresql://u:p@db.example.com/app", sslmode="invalid")

    with pytest.raises(DatabaseConfigurationError, match="conflicting sslmode"):
        normalize_database_url("postgresql://u:p@db.example.com/app?sslmode=require&sslmode=disable")

    with pytest.raises(DatabaseConfigurationError):
        normalize_database_url("postgresql://u:p@db.example.com/app?sslmode=require&sslmode=invalid")

    same_ssl = normalize_database_url("postgresql://u:p@db.example.com/app?sslmode=require&sslmode=require")
    assert make_url(same_ssl).query["sslmode"] == "require"


def test_database_settings_repr_hides_secrets():
    secret = "SuperSecretDbPass999!"
    settings = DatabaseSettings.from_env(
        {"DATABASE_URL": f"postgres://svc:{secret}@db.example.com/sentinelops?sslmode=require"}
    )
    rendered = repr(settings)
    assert secret not in rendered
    assert "raw_url" not in rendered


def test_database_settings_precedence_and_defaults():
    cfg_render = DatabaseSettings.from_env(
        {
            "DATABASE_URL": "postgres://render_user:render_pw@dpg-host/sentinelops?sslmode=require",
            "SENTINELOPS_DB_HOST": "ignored-host",
        }
    )
    assert cfg_render.host == "dpg-host"
    assert cfg_render.user == "render_user"
    assert cfg_render.password == "render_pw"
    assert cfg_render.port == 5432
    assert cfg_render.sslmode == "require"
    assert cfg_render.sqlalchemy_url.startswith("postgresql+psycopg://")
    assert cfg_render.pool_size == 5
    assert cfg_render.max_overflow == 5
    assert cfg_render.pool_timeout == 30
    assert cfg_render.pool_recycle == 1800
    assert cfg_render.connect_timeout == 10
    assert cfg_render.statement_timeout_ms is None

    cfg_explicit = DatabaseSettings.from_env(
        {
            "SENTINELOPS_DATABASE_URL": "postgresql://override:pw@override-host:6432/main",
            "DATABASE_URL": "postgres://render_user:render_pw@dpg-host/sentinelops",
            "SENTINELOPS_DB_SSLMODE": "verify-full",
        }
    )
    assert cfg_explicit.host == "override-host"
    assert cfg_explicit.port == 6432
    assert cfg_explicit.sslmode == "verify-full"


def test_database_settings_discrete_vars_and_positional_compat():
    positional = DatabaseSettings("127.0.0.1", 5432, "sentinelops_test", "u", "p")
    assert positional.sqlalchemy_url == "postgresql+psycopg://u:p@127.0.0.1:5432/sentinelops_test"

    discrete = DatabaseSettings.from_env(
        {
            "SENTINELOPS_DB_HOST": "127.0.0.1",
            "SENTINELOPS_DB_PORT": "5433",
            "SENTINELOPS_DB_NAME": "sentinelops",
            "SENTINELOPS_DB_USER": "svc",
            "SENTINELOPS_DB_PASSWORD": "p@ss/word",
            "SENTINELOPS_DB_SSLMODE": "require",
            "SENTINELOPS_DB_POOL_SIZE": "8",
            "SENTINELOPS_DB_MAX_OVERFLOW": "4",
            "SENTINELOPS_DB_POOL_TIMEOUT": "15",
            "SENTINELOPS_DB_POOL_RECYCLE": "900",
            "SENTINELOPS_DB_CONNECT_TIMEOUT": "5",
            "SENTINELOPS_DB_STATEMENT_TIMEOUT_MS": "30000",
        }
    )
    assert "sslmode=require" in discrete.sqlalchemy_url
    assert discrete.pool_size == 8
    assert discrete.max_overflow == 4
    assert discrete.pool_timeout == 15
    assert discrete.pool_recycle == 900
    assert discrete.connect_timeout == 5
    assert discrete.statement_timeout_ms == 30000


@pytest.mark.parametrize(
    "bad_env",
    [
        {"SENTINELOPS_DB_SSLMODE": "bogus"},
        {"SENTINELOPS_DB_POOL_SIZE": "0"},
        {"SENTINELOPS_DB_MAX_OVERFLOW": "-1"},
        {"SENTINELOPS_DB_CONNECT_TIMEOUT": "0"},
        {"SENTINELOPS_DB_STATEMENT_TIMEOUT_MS": "abc"},
        {"SENTINELOPS_DB_STATEMENT_TIMEOUT_MS": "0"},
    ],
)
def test_database_settings_rejects_invalid_pool_or_ssl(bad_env):
    env = {"DATABASE_URL": "postgresql://u:p@localhost/app"}
    env.update(bad_env)
    with pytest.raises(DatabaseConfigurationError):
        DatabaseSettings.from_env(env)


def test_make_engine_from_settings_forwards_pool_and_timeouts(monkeypatch):
    captured = {}

    def _fake_create_engine(url, **kwargs):
        captured["url"] = url
        captured["kwargs"] = kwargs
        return object()

    monkeypatch.setattr(session_mod, "create_engine", _fake_create_engine)
    settings = DatabaseSettings.from_env(
        {
            "DATABASE_URL": "postgres://u:p@db.internal/app",
            "SENTINELOPS_DB_SSLMODE": "require",
            "SENTINELOPS_DB_POOL_SIZE": "3",
            "SENTINELOPS_DB_MAX_OVERFLOW": "2",
            "SENTINELOPS_DB_POOL_TIMEOUT": "12",
            "SENTINELOPS_DB_POOL_RECYCLE": "600",
            "SENTINELOPS_DB_CONNECT_TIMEOUT": "7",
            "SENTINELOPS_DB_STATEMENT_TIMEOUT_MS": "15000",
        }
    )
    session_mod.make_engine_from_settings(settings)
    assert captured["url"].startswith("postgresql+psycopg://u:p@db.internal/app?sslmode=require")
    assert captured["kwargs"] == {
        "pool_pre_ping": True,
        "pool_size": 3,
        "max_overflow": 2,
        "pool_timeout": 12,
        "pool_recycle": 600,
        "connect_args": {
            "connect_timeout": 7,
            "options": "-c statement_timeout=15000",
        },
    }


def test_create_app_runs_lifespan_shutdown_hook():
    events: list[str] = []

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        events.append("startup")
        try:
            yield
        finally:
            events.append("shutdown")

    app = create_app(
        lambda: None,  # type: ignore[arg-type]
        lifespan=lifespan,
        security_settings=ApiSecuritySettings.for_testing(),
    )
    with TestClient(app) as client:
        assert client.get("/health/live").status_code == 200
        assert events == ["startup"]
    assert events == ["startup", "shutdown"]
