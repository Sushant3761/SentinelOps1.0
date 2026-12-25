"""Validated environment settings for Phase 4 investigation."""

import os
from dataclasses import dataclass

from sentinelops.investigation.contracts import InvestigationConfigurationError


@dataclass(frozen=True)
class InvestigationSettings:
    backend: str
    model_id: str
    timeout_seconds: float
    lease_seconds: int
    max_attempts: int
    max_validation_retries: int
    max_prompt_bytes: int
    max_response_bytes: int
    max_report_bytes: int
    owner: str

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "InvestigationSettings":
        values = os.environ if env is None else env

        def integer(name: str, default: str, minimum: int, maximum: int) -> int:
            try:
                result = int(values.get(name, default))
            except ValueError as exc:
                raise InvestigationConfigurationError(f"{name} must be an integer") from exc
            if not minimum <= result <= maximum:
                raise InvestigationConfigurationError(f"{name} must be between {minimum} and {maximum}")
            return result

        def number(name: str, default: str, minimum: float, maximum: float) -> float:
            try:
                result = float(values.get(name, default))
            except ValueError as exc:
                raise InvestigationConfigurationError(f"{name} must be numeric") from exc
            if not minimum <= result <= maximum:
                raise InvestigationConfigurationError(f"{name} must be between {minimum} and {maximum}")
            return result

        backend = values.get("SENTINELOPS_INVESTIGATION_BACKEND", "disabled").strip().lower()
        if backend not in {"disabled", "fake"}:
            raise InvestigationConfigurationError(
                "SENTINELOPS_INVESTIGATION_BACKEND must be 'disabled' or 'fake'"
            )

        owner = values.get("SENTINELOPS_INVESTIGATION_OWNER", f"investigator-{os.getpid()}").strip()
        if not owner or len(owner) > 91:
            raise InvestigationConfigurationError(
                "SENTINELOPS_INVESTIGATION_OWNER must be non-empty and <= 91 characters"
            )

        timeout = number("SENTINELOPS_INVESTIGATION_TIMEOUT_SECONDS", "20", 0.5, 120.0)
        lease = integer("SENTINELOPS_INVESTIGATION_LEASE_SECONDS", "90", 5, 600)
        if lease < timeout:
            raise InvestigationConfigurationError(
                "SENTINELOPS_INVESTIGATION_LEASE_SECONDS must be >= timeout"
            )

        return cls(
            backend=backend,
            model_id=values.get("SENTINELOPS_INVESTIGATION_MODEL_ID", "fake-deterministic-v1").strip()
            or "fake-deterministic-v1",
            timeout_seconds=timeout,
            lease_seconds=lease,
            max_attempts=integer("SENTINELOPS_INVESTIGATION_MAX_ATTEMPTS", "3", 1, 10),
            max_validation_retries=integer("SENTINELOPS_INVESTIGATION_MAX_VALIDATION_RETRIES", "1", 0, 1),
            max_prompt_bytes=integer("SENTINELOPS_INVESTIGATION_MAX_PROMPT_BYTES", "49152", 1024, 262_144),
            max_response_bytes=integer("SENTINELOPS_INVESTIGATION_MAX_RESPONSE_BYTES", "65536", 1024, 262_144),
            max_report_bytes=integer("SENTINELOPS_INVESTIGATION_MAX_REPORT_BYTES", "65536", 1024, 262_144),
            owner=owner,
        )
