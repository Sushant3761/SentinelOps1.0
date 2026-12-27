"""Environment-backed database configuration with URL normalization, SSL, and pooling."""

import os
from dataclasses import dataclass, field
from urllib.parse import quote_plus

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

_ALLOWED_SSLMODES = frozenset({"disable", "allow", "prefer", "require", "verify-ca", "verify-full"})
_POSTGRES_SCHEMES = frozenset({"postgres", "postgresql", "postgresql+psycopg"})


class DatabaseConfigurationError(ValueError):
    pass


def _parse_int(env: dict[str, str], name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise DatabaseConfigurationError(f"{name} must be an integer") from exc
    if not minimum <= value <= maximum:
        raise DatabaseConfigurationError(f"{name} must be between {minimum} and {maximum}")
    return value


def _parse_optional_int(env: dict[str, str], name: str, *, minimum: int, maximum: int) -> int | None:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return None
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise DatabaseConfigurationError(f"{name} must be an integer") from exc
    if not minimum <= value <= maximum:
        raise DatabaseConfigurationError(f"{name} must be between {minimum} and {maximum}")
    return value


def _validate_sslmode(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    normalized = value.strip().lower()
    if normalized not in _ALLOWED_SSLMODES:
        allowed = ", ".join(sorted(_ALLOWED_SSLMODES))
        raise DatabaseConfigurationError(f"SENTINELOPS_DB_SSLMODE must be one of: {allowed}")
    return normalized


def normalize_database_url(raw_url: str, *, sslmode: str | None = None) -> str:
    """Validate and normalize a PostgreSQL URL for SQLAlchemy 2 + psycopg3."""
    candidate = raw_url.strip()
    if not candidate:
        raise DatabaseConfigurationError("Database URL must not be empty")
    try:
        url = make_url(candidate)
    except ArgumentError as exc:
        raise DatabaseConfigurationError("Database URL could not be parsed") from exc

    drivername = url.drivername.lower()
    if drivername not in _POSTGRES_SCHEMES:
        raise DatabaseConfigurationError(
            "Database URL scheme must be postgres://, postgresql://, or postgresql+psycopg://"
        )
    if not url.host:
        raise DatabaseConfigurationError("Database URL must include a host")
    if not url.database:
        raise DatabaseConfigurationError("Database URL must include a database name")

    explicit_sslmode = _validate_sslmode(sslmode)
    raw_existing_sslmode = url.query.get("sslmode")
    existing_sslmode: str | None = None
    if isinstance(raw_existing_sslmode, tuple):
        validated_modes = [_validate_sslmode(item) for item in raw_existing_sslmode]
        non_empty = [mode for mode in validated_modes if mode is not None]
        if len(set(non_empty)) > 1:
            raise DatabaseConfigurationError("Database URL contains conflicting sslmode parameters")
        existing_sslmode = non_empty[0] if non_empty else None
    elif isinstance(raw_existing_sslmode, str) and raw_existing_sslmode.strip():
        existing_sslmode = _validate_sslmode(raw_existing_sslmode)

    query = dict(url.query)
    if explicit_sslmode is not None:
        query["sslmode"] = explicit_sslmode
    elif existing_sslmode is not None:
        query["sslmode"] = existing_sslmode

    normalized = url.set(drivername="postgresql+psycopg", query=query)
    return normalized.render_as_string(hide_password=False)


@dataclass(frozen=True)
class DatabaseSettings:
    host: str
    port: int
    name: str
    user: str
    password: str = field(repr=False)
    sslmode: str | None = None
    raw_url: str | None = field(default=None, repr=False)
    pool_size: int = 5
    max_overflow: int = 5
    pool_timeout: int = 30
    pool_recycle: int = 1800
    connect_timeout: int = 10
    statement_timeout_ms: int | None = None

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> "DatabaseSettings":
        env = os.environ if environ is None else environ
        sslmode = _validate_sslmode(env.get("SENTINELOPS_DB_SSLMODE"))
        pool_size = _parse_int(env, "SENTINELOPS_DB_POOL_SIZE", 5, minimum=1, maximum=100)
        max_overflow = _parse_int(env, "SENTINELOPS_DB_MAX_OVERFLOW", 5, minimum=0, maximum=100)
        pool_timeout = _parse_int(env, "SENTINELOPS_DB_POOL_TIMEOUT", 30, minimum=1, maximum=300)
        pool_recycle = _parse_int(env, "SENTINELOPS_DB_POOL_RECYCLE", 1800, minimum=0, maximum=86400)
        connect_timeout = _parse_int(env, "SENTINELOPS_DB_CONNECT_TIMEOUT", 10, minimum=1, maximum=120)
        statement_timeout_ms = _parse_optional_int(
            env, "SENTINELOPS_DB_STATEMENT_TIMEOUT_MS", minimum=1, maximum=3_600_000
        )

        url_env = env.get("SENTINELOPS_DATABASE_URL", "").strip() or env.get("DATABASE_URL", "").strip()
        if url_env:
            normalized = normalize_database_url(url_env, sslmode=sslmode)
            parsed = make_url(normalized)
            effective_sslmode = parsed.query.get("sslmode")
            if isinstance(effective_sslmode, tuple):
                effective_sslmode = effective_sslmode[0] if effective_sslmode else None
            return cls(
                host=parsed.host or "",
                port=parsed.port or 5432,
                name=parsed.database or "",
                user=parsed.username or "",
                password=parsed.password or "",
                sslmode=effective_sslmode,
                raw_url=normalized,
                pool_size=pool_size,
                max_overflow=max_overflow,
                pool_timeout=pool_timeout,
                pool_recycle=pool_recycle,
                connect_timeout=connect_timeout,
                statement_timeout_ms=statement_timeout_ms,
            )

        required = ("SENTINELOPS_DB_HOST", "SENTINELOPS_DB_NAME", "SENTINELOPS_DB_USER", "SENTINELOPS_DB_PASSWORD")
        missing = [key for key in required if not env.get(key)]
        if missing:
            raise DatabaseConfigurationError("Missing database configuration: " + ", ".join(missing))
        try:
            port = int(env.get("SENTINELOPS_DB_PORT", "5432"))
        except ValueError as exc:
            raise DatabaseConfigurationError("SENTINELOPS_DB_PORT must be an integer") from exc
        if not 1 <= port <= 65535:
            raise DatabaseConfigurationError("SENTINELOPS_DB_PORT must be between 1 and 65535")
        return cls(
            env[required[0]],
            port,
            env[required[1]],
            env[required[2]],
            env[required[3]],
            sslmode=sslmode,
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_timeout=pool_timeout,
            pool_recycle=pool_recycle,
            connect_timeout=connect_timeout,
            statement_timeout_ms=statement_timeout_ms,
        )

    @property
    def sqlalchemy_url(self) -> str:
        if self.raw_url is not None:
            return self.raw_url
        base = "postgresql+psycopg://{}:{}@{}:{}/{}".format(
            quote_plus(self.user), quote_plus(self.password), self.host, self.port, quote_plus(self.name)
        )
        if self.sslmode is not None:
            return f"{base}?sslmode={quote_plus(self.sslmode)}"
        return base
