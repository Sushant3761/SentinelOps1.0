"""Validated queue and worker runtime settings."""

import os
from dataclasses import dataclass


class QueueConfigurationError(ValueError):
    pass


@dataclass(frozen=True)
class QueueSettings:
    backend: str
    region: str
    queue_url: str | None
    dlq_url: str | None
    poll_seconds: int
    batch_size: int
    visibility_seconds: int
    lease_seconds: int
    max_attempts: int
    backoff_seconds: float
    max_backoff_seconds: float

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "QueueSettings":
        values = os.environ if env is None else env
        def integer(name: str, default: str, minimum: int) -> int:
            try:
                result = int(values.get(name, default))
            except ValueError as exc:
                raise QueueConfigurationError(f"{name} must be an integer") from exc
            if result < minimum:
                raise QueueConfigurationError(f"{name} must be >= {minimum}")
            return result
        def number(name: str, default: str) -> float:
            try:
                result = float(values.get(name, default))
            except ValueError as exc:
                raise QueueConfigurationError(f"{name} must be numeric") from exc
            if result <= 0:
                raise QueueConfigurationError(f"{name} must be positive")
            return result
        backend = values.get("SENTINELOPS_QUEUE_BACKEND", "postgres").lower()
        if backend not in {"postgres", "sqs"}:
            raise QueueConfigurationError("SENTINELOPS_QUEUE_BACKEND must be 'postgres' or 'sqs'")
        queue_url, dlq_url = values.get("SENTINELOPS_SQS_QUEUE_URL"), values.get("SENTINELOPS_SQS_DLQ_URL")
        if backend == "sqs" and not queue_url:
            raise QueueConfigurationError("SENTINELOPS_SQS_QUEUE_URL is required for the sqs backend")
        if backend == "sqs" and not dlq_url:
            raise QueueConfigurationError("SENTINELOPS_SQS_DLQ_URL is required for the sqs backend")
        backoff = number("SENTINELOPS_RETRY_BACKOFF_SECONDS", "1")
        maximum = number("SENTINELOPS_RETRY_MAX_BACKOFF_SECONDS", "60")
        if maximum < backoff:
            raise QueueConfigurationError("maximum retry backoff must be >= initial retry backoff")
        return cls(backend, values.get("AWS_REGION", "us-east-1"), queue_url, dlq_url,
                   integer("SENTINELOPS_POLL_SECONDS", "3", 1), integer("SENTINELOPS_BATCH_SIZE", "1", 1),
                   integer("SENTINELOPS_VISIBILITY_SECONDS", "60", 1), integer("SENTINELOPS_LEASE_SECONDS", "60", 1),
                   integer("SENTINELOPS_MAX_ATTEMPTS", "5", 1), backoff, maximum)
