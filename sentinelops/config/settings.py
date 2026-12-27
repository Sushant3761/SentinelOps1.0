"""Environment-backed API security settings with fail-closed production checks."""

import os
from dataclasses import dataclass, field

_ALLOWED_ENVS = frozenset({"development", "test", "production"})
_MIN_PROD_KEY_LENGTH = 32


class SecurityConfigurationError(ValueError):
    """Raised when API security configuration is missing, invalid, or unsafe."""


def _parse_bool(env: dict[str, str], name: str, default: bool) -> bool:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise SecurityConfigurationError(f"{name} must be a boolean value")


def _parse_int(env: dict[str, str], name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise SecurityConfigurationError(f"{name} must be an integer") from exc
    if not minimum <= value <= maximum:
        raise SecurityConfigurationError(f"{name} must be between {minimum} and {maximum}")
    return value


def _parse_origins(raw: str | None) -> tuple[str, ...]:
    if raw is None or not raw.strip():
        return ()
    origins = tuple(item.strip() for item in raw.split(",") if item.strip())
    for origin in origins:
        if origin == "*":
            continue
        if not (origin.startswith("https://") or origin.startswith("http://")):
            raise SecurityConfigurationError(
                "SENTINELOPS_ALLOWED_ORIGINS entries must start with https:// or http://"
            )
    return origins


@dataclass(frozen=True)
class ApiSecuritySettings:
    """Validated runtime security settings for the FastAPI service."""

    env: str
    auth_enabled: bool
    ingest_api_key: str | None = field(repr=False)
    read_api_key: str | None = field(repr=False)
    rate_limit_enabled: bool
    ingest_rate_limit_per_minute: int
    read_rate_limit_per_minute: int
    rate_limit_max_buckets: int
    trust_proxy_headers: bool
    max_request_bytes: int
    allowed_origins: tuple[str, ...]
    enable_docs: bool
    service_name: str = "sentinelops-ingestion"

    def __post_init__(self) -> None:
        if self.env not in _ALLOWED_ENVS:
            allowed = ", ".join(sorted(_ALLOWED_ENVS))
            raise SecurityConfigurationError(f"SENTINELOPS_ENV must be one of: {allowed}")
        if self.max_request_bytes < 1024:
            raise SecurityConfigurationError("SENTINELOPS_MAX_REQUEST_BYTES must be >= 1024")
        if self.ingest_rate_limit_per_minute < 1 or self.read_rate_limit_per_minute < 1:
            raise SecurityConfigurationError("Rate limits must be >= 1 request per minute")
        if self.rate_limit_max_buckets < 1:
            raise SecurityConfigurationError("Rate limit max_buckets must be >= 1")

        if self.env == "production":
            if not self.auth_enabled:
                raise SecurityConfigurationError(
                    "SENTINELOPS_AUTH_ENABLED must be true in production"
                )
            if not self.ingest_api_key or not self.read_api_key:
                raise SecurityConfigurationError(
                    "SENTINELOPS_INGEST_API_KEY and SENTINELOPS_READ_API_KEY are required in production"
                )
            if len(self.ingest_api_key) < _MIN_PROD_KEY_LENGTH:
                raise SecurityConfigurationError(
                    f"SENTINELOPS_INGEST_API_KEY must be at least {_MIN_PROD_KEY_LENGTH} characters in production"
                )
            if len(self.read_api_key) < _MIN_PROD_KEY_LENGTH:
                raise SecurityConfigurationError(
                    f"SENTINELOPS_READ_API_KEY must be at least {_MIN_PROD_KEY_LENGTH} characters in production"
                )
            if self.ingest_api_key == self.read_api_key:
                raise SecurityConfigurationError(
                    "SENTINELOPS_INGEST_API_KEY and SENTINELOPS_READ_API_KEY must differ in production"
                )
            if "*" in self.allowed_origins:
                raise SecurityConfigurationError(
                    "Wildcard '*' is not allowed in SENTINELOPS_ALLOWED_ORIGINS in production"
                )
        elif self.auth_enabled:
            if not self.ingest_api_key or not self.read_api_key:
                raise SecurityConfigurationError(
                    "SENTINELOPS_INGEST_API_KEY and SENTINELOPS_READ_API_KEY are required when auth is enabled"
                )

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> "ApiSecuritySettings":
        env = os.environ if environ is None else environ
        runtime_env = (env.get("SENTINELOPS_ENV") or "development").strip().lower()
        if runtime_env not in _ALLOWED_ENVS:
            allowed = ", ".join(sorted(_ALLOWED_ENVS))
            raise SecurityConfigurationError(f"SENTINELOPS_ENV must be one of: {allowed}")

        ingest_key = (env.get("SENTINELOPS_INGEST_API_KEY") or "").strip() or None
        read_key = (env.get("SENTINELOPS_READ_API_KEY") or "").strip() or None
        keys_present = bool(ingest_key or read_key)

        is_prod = runtime_env == "production"
        auth_enabled = _parse_bool(env, "SENTINELOPS_AUTH_ENABLED", is_prod or keys_present)
        rate_limit_enabled = _parse_bool(env, "SENTINELOPS_RATE_LIMIT_ENABLED", is_prod)
        enable_docs = _parse_bool(env, "SENTINELOPS_ENABLE_DOCS", not is_prod)
        trust_proxy_headers = _parse_bool(env, "SENTINELOPS_TRUST_PROXY_HEADERS", False)

        return cls(
            env=runtime_env,
            auth_enabled=auth_enabled,
            ingest_api_key=ingest_key,
            read_api_key=read_key,
            rate_limit_enabled=rate_limit_enabled,
            ingest_rate_limit_per_minute=_parse_int(
                env, "SENTINELOPS_INGEST_RATE_LIMIT_PER_MINUTE", 60, minimum=1, maximum=100_000
            ),
            read_rate_limit_per_minute=_parse_int(
                env, "SENTINELOPS_READ_RATE_LIMIT_PER_MINUTE", 120, minimum=1, maximum=100_000
            ),
            rate_limit_max_buckets=_parse_int(
                env, "SENTINELOPS_RATE_LIMIT_MAX_BUCKETS", 10_000, minimum=10, maximum=1_000_000
            ),
            trust_proxy_headers=trust_proxy_headers,
            max_request_bytes=_parse_int(
                env, "SENTINELOPS_MAX_REQUEST_BYTES", 262_144, minimum=1024, maximum=10_485_760
            ),
            allowed_origins=_parse_origins(env.get("SENTINELOPS_ALLOWED_ORIGINS")),
            enable_docs=enable_docs,
        )

    @classmethod
    def for_testing(
        cls,
        *,
        auth_enabled: bool = False,
        ingest_api_key: str | None = None,
        read_api_key: str | None = None,
        rate_limit_enabled: bool = False,
        ingest_rate_limit_per_minute: int = 60,
        read_rate_limit_per_minute: int = 120,
        rate_limit_max_buckets: int = 10_000,
        trust_proxy_headers: bool = False,
        max_request_bytes: int = 262_144,
        allowed_origins: tuple[str, ...] = (),
        enable_docs: bool = True,
    ) -> "ApiSecuritySettings":
        """Explicit test-only factory so create_app() callers opt into test defaults."""
        return cls(
            env="test",
            auth_enabled=auth_enabled,
            ingest_api_key=ingest_api_key,
            read_api_key=read_api_key,
            rate_limit_enabled=rate_limit_enabled,
            ingest_rate_limit_per_minute=ingest_rate_limit_per_minute,
            read_rate_limit_per_minute=read_rate_limit_per_minute,
            rate_limit_max_buckets=rate_limit_max_buckets,
            trust_proxy_headers=trust_proxy_headers,
            max_request_bytes=max_request_bytes,
            allowed_origins=allowed_origins,
            enable_docs=enable_docs,
        )


Settings = ApiSecuritySettings
