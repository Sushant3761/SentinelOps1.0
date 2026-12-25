"""Deterministic output parsing, grounding validation, provenance enrichment, and sanitization."""

import json
from dataclasses import dataclass
from uuid import UUID

from pydantic import ValidationError

from sentinelops.evidence.sanitizer import sanitize_text
from sentinelops.investigation.contracts import (
    EvidenceSnapshot,
    GroundingStatus,
    GroundingValidationError,
    InvestigationContext,
    InvestigationReport,
    OutputSchemaError,
    ResponseTooLargeError,
    USABLE_EVIDENCE_STATUSES,
    canonical_report_hash,
)


@dataclass(frozen=True)
class ValidatedInvestigation:
    report: InvestigationReport
    report_dict: dict
    report_hash: str
    cited_evidence_ids: list[str]
    grounding_status: GroundingStatus


def _clean(text: str, max_length: int) -> str:
    sanitized, _ = sanitize_text(text, max_length)
    return sanitized or "[REDACTED]"


def parse_and_validate_report(
    raw_text: str,
    context: InvestigationContext,
    *,
    max_report_bytes: int = 65536,
) -> ValidatedInvestigation:
    """Parse raw model JSON, validate schema, verify evidence grounding, and enrich provenance."""
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise OutputSchemaError("INVALID_JSON", f"Model output is not valid JSON: {exc.msg}") from exc

    if not isinstance(parsed, dict):
        raise OutputSchemaError("INVALID_OUTPUT_SCHEMA", "Model output must be a JSON object")

    try:
        report = InvestigationReport.model_validate(parsed)
    except ValidationError as exc:
        raise OutputSchemaError(
            "INVALID_OUTPUT_SCHEMA",
            f"Model output failed schema validation ({len(exc.errors())} error(s))",
        ) from exc

    evidence_map: dict[UUID, EvidenceSnapshot] = {item.id: item for item in context.evidence_items}
    usable_ids = {eid for eid, item in evidence_map.items() if item.status in USABLE_EVIDENCE_STATUSES}
    cited: set[UUID] = set()

    def _verify_ids(ids: list[UUID], *, require_usable: bool, field_name: str) -> None:
        for eid in ids:
            if eid not in evidence_map:
                raise GroundingValidationError(
                    "INVALID_EVIDENCE_REFERENCE",
                    f"{field_name} references unknown or cross-incident evidence ID: {eid}",
                )
            if require_usable and eid not in usable_ids:
                raise GroundingValidationError(
                    "UNSUPPORTED_FACT_CLAIM",
                    f"{field_name} cites non-usable evidence item {eid} (status={evidence_map[eid].status})",
                )
            cited.add(eid)

    # Zero usable evidence -> NO verified observed facts allowed.
    if not usable_ids and report.observed_facts:
        raise GroundingValidationError(
            "UNSUPPORTED_FACT_CLAIM",
            "observed_facts must be empty when no usable evidence exists for the incident",
        )

    enriched_facts = []
    for fact in report.observed_facts:
        _verify_ids(fact.evidence_ids, require_usable=True, field_name="observed_facts")
        # Overwrite provenance_types deterministically from DB evidence records (never trust model).
        prov_types = sorted({evidence_map[eid].evidence_type for eid in fact.evidence_ids})
        enriched_facts.append(
            fact.model_copy(
                update={
                    "statement": _clean(fact.statement, 1024),
                    "provenance_types": prov_types,
                }
            )
        )

    sanitized_hypotheses = []
    for hyp in report.hypotheses:
        _verify_ids(hyp.supporting_evidence_ids, require_usable=False, field_name="hypotheses")
        sanitized_hypotheses.append(
            hyp.model_copy(
                update={
                    "statement": _clean(hyp.statement, 1024),
                    "rationale": _clean(hyp.rationale, 1024),
                }
            )
        )

    sanitized_factors = []
    for factor in report.contributing_factors:
        _verify_ids(factor.evidence_ids, require_usable=False, field_name="contributing_factors")
        sanitized_factors.append(
            factor.model_copy(update={"factor": _clean(factor.factor, 512)})
        )

    _verify_ids(report.impact_assessment.evidence_ids, require_usable=False, field_name="impact_assessment")
    sanitized_impact = report.impact_assessment.model_copy(
        update={"scope": _clean(report.impact_assessment.scope, 1024)}
    )

    sanitized_steps = [
        step.model_copy(
            update={
                "step": _clean(step.step, 512),
                "rationale": _clean(step.rationale, 512),
            }
        )
        for step in report.diagnostic_next_steps
    ]

    limitations = [_clean(text, 512) for text in report.limitations]
    missing_evidence = [_clean(text, 512) for text in report.missing_evidence]

    overall_confidence = report.overall_confidence
    grounding_status: GroundingStatus = "verified"

    if not usable_ids or context.evidence_completeness in {"failed", "unsupported", "missing"}:
        overall_confidence = "insufficient_evidence"
        grounding_status = "verified_limited"
        if not any(eid in usable_ids for eid in sanitized_impact.evidence_ids):
            sanitized_impact = sanitized_impact.model_copy(
                update={
                    "confidence": "insufficient_evidence",
                    "severity_assessment": "unknown",
                }
            )
        else:
            sanitized_impact = sanitized_impact.model_copy(
                update={"confidence": "insufficient_evidence"}
            )
        if not limitations:
            limitations.append(f"Evidence completeness is '{context.evidence_completeness}'.")
        if not missing_evidence:
            missing_evidence.append("No usable evidence items were available for investigation.")
    elif context.evidence_completeness == "partial":
        if overall_confidence == "high":
            overall_confidence = "medium"
        if sanitized_impact.confidence == "high":
            sanitized_impact = sanitized_impact.model_copy(update={"confidence": "medium"})
        grounding_status = "verified_limited"
        for item in context.evidence_items:
            if item.status not in USABLE_EVIDENCE_STATUSES:
                note = f"{item.collector_id} ({item.status})"
                if note not in missing_evidence:
                    missing_evidence.append(note)
        if not limitations:
            limitations.append("Investigation based on partial evidence; some collectors did not succeed.")

    final_report = report.model_copy(
        update={
            "summary": _clean(report.summary, 2048),
            "overall_confidence": overall_confidence,
            "observed_facts": enriched_facts,
            "hypotheses": sanitized_hypotheses,
            "contributing_factors": sanitized_factors,
            "impact_assessment": sanitized_impact,
            "diagnostic_next_steps": sanitized_steps,
            "limitations": limitations[:30],
            "missing_evidence": missing_evidence[:30],
        }
    )

    report_dict = final_report.model_dump(mode="json")
    encoded_size = len(json.dumps(report_dict, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    if encoded_size > max_report_bytes:
        raise ResponseTooLargeError(
            f"Validated report size {encoded_size} bytes exceeds limit {max_report_bytes} bytes",
            code="REPORT_TOO_LARGE",
        )

    return ValidatedInvestigation(
        report=final_report,
        report_dict=report_dict,
        report_hash=canonical_report_hash(report_dict),
        cited_evidence_ids=sorted(str(eid) for eid in cited),
        grounding_status=grounding_status,
    )
