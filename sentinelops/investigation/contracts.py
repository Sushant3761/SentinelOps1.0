"""Contracts, report schema, typed errors, and idempotency helpers for Phase 4."""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from sentinelops.ingestion.validators import validate_account_id, validate_aware_timestamp

ConfidenceLevel = Literal["high", "medium", "low", "insufficient_evidence"]
EvidenceCompleteness = Literal["complete", "partial", "failed", "unsupported", "missing"]
InvestigationRunStatus = Literal[
    "pending",
    "running",
    "completed",
    "completed_limited",
    "failed_retryable",
    "failed_validation",
    "failed",
]
GroundingStatus = Literal["verified", "verified_limited"]
FindingKind = Literal[
    "observed_fact",
    "hypothesis",
    "contributing_factor",
    "diagnostic_step",
]

PROMPT_VERSION = "1.0"
REPORT_SCHEMA_VERSION = "1.0"
TERMINAL_INVESTIGATION_STATUSES = frozenset({"completed", "completed_limited", "failed_validation", "failed"})
SUCCESSFUL_INVESTIGATION_STATUSES = frozenset({"completed", "completed_limited"})
USABLE_EVIDENCE_STATUSES = frozenset({"collected", "empty"})


class InvestigationError(RuntimeError):
    """Base error for categorized investigation failures."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class InvestigationConfigurationError(ValueError):
    """Invalid investigation configuration."""


class RetryableProviderError(InvestigationError):
    """Transient model provider error eligible for retry."""


class PermanentProviderError(InvestigationError):
    """Non-retryable model provider error."""


class ProviderTimeoutError(RetryableProviderError):
    """Model provider exceeded its bounded timeout."""

    def __init__(self, message: str = "Model provider timed out") -> None:
        super().__init__("PROVIDER_TIMEOUT", message)


class OutputSchemaError(InvestigationError):
    """Malformed JSON or Pydantic schema error (eligible for 1 bounded retry)."""


class GroundingValidationError(InvestigationError):
    """Invalid evidence ref or unsupported factual claim (immediately terminal)."""


class ResponseTooLargeError(InvestigationError):
    """Model response or validated report exceeded size limit (immediately terminal)."""

    def __init__(
        self,
        message: str = "Model response exceeded maximum allowed size",
        *,
        code: str = "RESPONSE_TOO_LARGE",
    ) -> None:
        super().__init__(code, message)


class PromptTooLargeError(InvestigationError):
    """Serialized prompt exceeded max_prompt_bytes (immediately terminal)."""

    def __init__(self, message: str = "Investigation prompt exceeded maximum allowed size") -> None:
        super().__init__("PROMPT_TOO_LARGE", message)


class ObservedFact(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    statement: str = Field(min_length=1, max_length=1024)
    evidence_ids: list[UUID] = Field(min_length=1, max_length=25)
    provenance_types: list[str] = Field(default_factory=list, max_length=25)


class Hypothesis(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    statement: str = Field(min_length=1, max_length=1024)
    confidence: ConfidenceLevel
    supporting_evidence_ids: list[UUID] = Field(default_factory=list, max_length=25)
    rationale: str = Field(min_length=1, max_length=1024)


class ContributingFactor(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    factor: str = Field(min_length=1, max_length=512)
    confidence: ConfidenceLevel
    evidence_ids: list[UUID] = Field(default_factory=list, max_length=25)


class ImpactAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scope: str = Field(min_length=1, max_length=1024)
    severity_assessment: Literal["critical", "high", "medium", "low", "unknown"]
    confidence: ConfidenceLevel
    evidence_ids: list[UUID] = Field(default_factory=list, max_length=25)


class DiagnosticNextStep(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    step: str = Field(min_length=1, max_length=512)
    read_only: Literal[True] = True
    rationale: str = Field(min_length=1, max_length=512)


class InvestigationReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"] = "1.0"
    summary: str = Field(min_length=1, max_length=2048)
    overall_confidence: ConfidenceLevel
    observed_facts: list[ObservedFact] = Field(default_factory=list, max_length=50)
    hypotheses: list[Hypothesis] = Field(default_factory=list, max_length=20)
    contributing_factors: list[ContributingFactor] = Field(default_factory=list, max_length=20)
    impact_assessment: ImpactAssessment
    diagnostic_next_steps: list[DiagnosticNextStep] = Field(default_factory=list, max_length=15)
    limitations: list[str] = Field(default_factory=list, max_length=30)
    missing_evidence: list[str] = Field(default_factory=list, max_length=30)


@dataclass(frozen=True)
class EvidenceSnapshot:
    id: UUID
    evidence_type: str
    provider: str
    collector_id: str
    resource_ref: str
    status: str
    collected_at: datetime
    observation_start: datetime | None
    observation_end: datetime | None
    payload: dict[str, Any]
    payload_hash: str
    truncated: bool
    error_code: str | None
    error_message: str | None
    provenance: dict[str, Any]


@dataclass(frozen=True)
class InvestigationContext:
    incident_id: UUID
    evidence_run_id: UUID | None
    evidence_completeness: EvidenceCompleteness
    source: str
    account_id: str
    region: str
    alarm_name: str
    resource_ref: str
    severity: str
    opened_at: datetime
    evidence_items: tuple[EvidenceSnapshot, ...]

    def __post_init__(self) -> None:
        validate_account_id(self.account_id)
        validate_aware_timestamp(self.opened_at)


@dataclass(frozen=True)
class ModelRequest:
    system_instructions: str
    untrusted_evidence_json: str
    schema_version: str
    prompt_version: str
    max_output_bytes: int
    timeout_seconds: float


@dataclass(frozen=True)
class ModelResponse:
    raw_text: str
    provider_id: str
    model_id: str
    latency_ms: int
    request_id: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


def canonical_report_hash(report: dict[str, Any]) -> str:
    serialized = json.dumps(report, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def investigation_idempotency_key(
    *,
    incident_id: UUID,
    evidence_run_id: UUID | None,
    evidence_hashes: list[str],
    prompt_version: str,
    schema_version: str,
    provider_id: str,
    model_id: str,
) -> str:
    parts = [
        str(incident_id),
        str(evidence_run_id) if evidence_run_id else "",
        ",".join(sorted(evidence_hashes)),
        prompt_version,
        schema_version,
        provider_id,
        model_id,
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def derive_evidence_completeness(
    *,
    evidence_run_status: str | None,
    evidence_items: list[EvidenceSnapshot] | tuple[EvidenceSnapshot, ...],
) -> EvidenceCompleteness:
    if not evidence_items:
        if evidence_run_status == "unsupported":
            return "unsupported"
        if evidence_run_status == "failed":
            return "failed"
        return "missing"
    usable = sum(1 for item in evidence_items if item.status in USABLE_EVIDENCE_STATUSES)
    if evidence_run_status == "unsupported":
        return "unsupported"
    if evidence_run_status == "complete" and usable == len(evidence_items):
        return "complete"
    if usable == 0:
        return "failed"
    return "partial"
