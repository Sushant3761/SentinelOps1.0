"""Environment-backed database configuration with safe defaults."""

import os
from dataclasses import dataclass
from urllib.parse import quote_plus


class DatabaseConfigurationError(ValueError):
    pass


@dataclass(frozen=True)
class DatabaseSettings:
    host: str
    port: int
    name: str
    user: str
    password: str

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> "DatabaseSettings":
        env = os.environ if environ is None else environ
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
        return cls(env[required[0]], port, env[required[1]], env[required[2]], env[required[3]])

    @property
    def sqlalchemy_url(self) -> str:
        return "postgresql+psycopg://{}:{}@{}:{}/{}".format(
            quote_plus(self.user), quote_plus(self.password), self.host, self.port, quote_plus(self.name)
        )
