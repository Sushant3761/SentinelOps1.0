"""Validated environment settings for read-only evidence collection."""

import os
from dataclasses import dataclass

from sentinelops.evidence.contracts import CollectionLimits, EvidenceConfigurationError

DEFAULT_COLLECTOR_IDS: tuple[str, ...] = (
    "aws.cloudwatch.alarm_metadata",
    "aws.cloudwatch.metric_observations",
    "aws.cloudwatch.alarm_history",
)


@dataclass(frozen=True)
class EvidenceSettings:
    backend: str
    region: str
    enabled_collectors: tuple[str, ...]
    collector_timeout_seconds: float
    total_timeout_seconds: float
    max_items: int
    max_payload_bytes: int
    max_string_length: int
    lookback_minutes: int
    lookahead_minutes: int
    allowed_account_ids: tuple[str, ...]
    allowed_regions: tuple[str, ...]

    @property
    def limits(self) -> CollectionLimits:
        return CollectionLimits(
            timeout_seconds=self.collector_timeout_seconds,
            max_items=self.max_items,
            max_payload_bytes=self.max_payload_bytes,
            max_string_length=self.max_string_length,
        )

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "EvidenceSettings":
        values = os.environ if env is None else env

        def integer(name: str, default: str, minimum: int, maximum: int) -> int:
            try:
                result = int(values.get(name, default))
            except ValueError as exc:
                raise EvidenceConfigurationError(f"{name} must be an integer") from exc
            if not minimum <= result <= maximum:
                raise EvidenceConfigurationError(f"{name} must be between {minimum} and {maximum}")
            return result

        def number(name: str, default: str, minimum: float, maximum: float) -> float:
            try:
                result = float(values.get(name, default))
            except ValueError as exc:
                raise EvidenceConfigurationError(f"{name} must be numeric") from exc
            if not minimum <= result <= maximum:
                raise EvidenceConfigurationError(f"{name} must be between {minimum} and {maximum}")
            return result

        def csv(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
            raw = values.get(name)
            if raw is None or not raw.strip():
                return default
            return tuple(item.strip() for item in raw.split(",") if item.strip())

        backend = values.get("SENTINELOPS_EVIDENCE_BACKEND", "disabled").strip().lower()
        if backend not in {"disabled", "aws"}:
            raise EvidenceConfigurationError(
                "SENTINELOPS_EVIDENCE_BACKEND must be 'disabled' or 'aws'"
            )

        collector_timeout = number("SENTINELOPS_EVIDENCE_TIMEOUT_SECONDS", "10", 0.5, 120.0)
        total_timeout = number("SENTINELOPS_EVIDENCE_TOTAL_TIMEOUT_SECONDS", "30", 1.0, 300.0)
        if total_timeout < collector_timeout:
            raise EvidenceConfigurationError(
                "SENTINELOPS_EVIDENCE_TOTAL_TIMEOUT_SECONDS must be >= collector timeout"
            )

        return cls(
            backend=backend,
            region=values.get("AWS_REGION", "us-east-1").strip() or "us-east-1",
            enabled_collectors=csv("SENTINELOPS_ENABLED_COLLECTORS", DEFAULT_COLLECTOR_IDS),
            collector_timeout_seconds=collector_timeout,
            total_timeout_seconds=total_timeout,
            max_items=integer("SENTINELOPS_EVIDENCE_MAX_ITEMS", "25", 1, 500),
            max_payload_bytes=integer("SENTINELOPS_EVIDENCE_MAX_PAYLOAD_BYTES", "65536", 1024, 1_048_576),
            max_string_length=integer("SENTINELOPS_EVIDENCE_MAX_STRING_LENGTH", "2048", 64, 16384),
            lookback_minutes=integer("SENTINELOPS_EVIDENCE_LOOKBACK_MINUTES", "60", 1, 1440),
            lookahead_minutes=integer("SENTINELOPS_EVIDENCE_LOOKAHEAD_MINUTES", "10", 0, 240),
            allowed_account_ids=csv("SENTINELOPS_ALLOWED_ACCOUNT_IDS", ()),
            allowed_regions=csv("SENTINELOPS_ALLOWED_REGIONS", ()),
        )
