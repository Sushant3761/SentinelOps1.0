import json
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from sentinelops.investigation.contracts import (
    EvidenceSnapshot,
    GroundingValidationError,
    InvestigationContext,
    OutputSchemaError,
    ResponseTooLargeError,
)
from sentinelops.investigation.grounding import parse_and_validate_report


def _item(status="collected", evidence_type="alarm_metadata"):
    return EvidenceSnapshot(
        id=uuid4(),
        evidence_type=evidence_type,
        provider="aws",
        collector_id=f"aws.cloudwatch.{evidence_type}",
        resource_ref="arn:aws:cloudwatch:us-east-1:123456789012:alarm:a",
        status=status,
        collected_at=datetime(2026, 11, 3, 14, 32, 18, tzinfo=timezone.utc),
        observation_start=None,
        observation_end=None,
        payload={"state": "ALARM"},
        payload_hash="h" * 64,
        truncated=False,
        error_code="ACCESS_DENIED" if status == "failed" else None,
        error_message="denied" if status == "failed" else None,
        provenance={"schema_version": 1},
    )


def _ctx(items, completeness="complete"):
    return InvestigationContext(
        incident_id=uuid4(),
        evidence_run_id=uuid4(),
        evidence_completeness=completeness,
        source="aws.cloudwatch",
        account_id="123456789012",
        region="us-east-1",
        alarm_name="payments-5xx",
        resource_ref="arn:aws:cloudwatch:us-east-1:123456789012:alarm:payments-5xx",
        severity="critical",
        opened_at=datetime(2026, 11, 3, 14, 32, 18, tzinfo=timezone.utc),
        evidence_items=tuple(items),
    )


def _report_json(fact_ids, *, confidence="high", summary="Alarm fired", extra=None):
    data = {
        "schema_version": "1.0",
        "summary": summary,
        "overall_confidence": confidence,
        "observed_facts": [
            {
                "statement": "Alarm entered ALARM state",
                "evidence_ids": [str(i) for i in fact_ids],
                "provenance_types": ["model_spoofed_type"],
            }
        ]
        if fact_ids
        else [],
        "hypotheses": [],
        "contributing_factors": [],
        "impact_assessment": {
            "scope": "payments-5xx alarm",
            "severity_assessment": "critical",
            "confidence": confidence,
            "evidence_ids": [str(i) for i in fact_ids],
        },
        "diagnostic_next_steps": [
            {"step": "Review recent deployments", "read_only": True, "rationale": "read-only check"}
        ],
        "limitations": [],
        "missing_evidence": [],
    }
    if extra:
        data.update(extra)
    return json.dumps(data)


def test_valid_grounding_enriches_provenance_and_sanitizes():
    ev = _item("collected", "alarm_metadata")
    validated = parse_and_validate_report(
        _report_json([ev.id], summary="Summary password=leak\x00"),
        _ctx([ev], "complete"),
    )
    assert validated.grounding_status == "verified"
    assert validated.cited_evidence_ids == [str(ev.id)]
    assert validated.report.observed_facts[0].provenance_types == ["alarm_metadata"]
    assert "leak" not in validated.report.summary
    assert "\x00" not in validated.report.summary


def test_rejects_hallucinated_or_cross_incident_evidence_id():
    ev = _item("collected")
    other_id = uuid4()
    with pytest.raises(GroundingValidationError) as exc:
        parse_and_validate_report(_report_json([other_id]), _ctx([ev]))
    assert exc.value.code == "INVALID_EVIDENCE_REFERENCE"


def test_rejects_fact_citing_failed_evidence_item():
    bad = _item("failed", "alarm_history")
    with pytest.raises(GroundingValidationError) as exc:
        parse_and_validate_report(_report_json([bad.id]), _ctx([bad], "failed"))
    assert exc.value.code == "UNSUPPORTED_FACT_CLAIM"


def test_rejects_fact_citing_timed_out_evidence_item():
    timed_out = _item("timeout", "metric_observations")
    with pytest.raises(GroundingValidationError) as exc:
        parse_and_validate_report(_report_json([timed_out.id]), _ctx([timed_out], "failed"))
    assert exc.value.code == "UNSUPPORTED_FACT_CLAIM"


def test_validates_evidence_ids_in_every_report_section():
    ev = _item("collected")
    ghost = str(uuid4())
    for section, payload in [
        (
            "hypotheses",
            {
                "hypotheses": [
                    {
                        "statement": "h",
                        "confidence": "low",
                        "supporting_evidence_ids": [ghost],
                        "rationale": "r",
                    }
                ]
            },
        ),
        (
            "contributing_factors",
            {
                "contributing_factors": [
                    {"factor": "f", "confidence": "low", "evidence_ids": [ghost]}
                ]
            },
        ),
        (
            "impact_assessment",
            {
                "impact_assessment": {
                    "scope": "s",
                    "severity_assessment": "medium",
                    "confidence": "low",
                    "evidence_ids": [ghost],
                }
            },
        ),
    ]:
        with pytest.raises(GroundingValidationError, match="unknown or cross-incident") as exc:
            parse_and_validate_report(_report_json([ev.id], extra=payload), _ctx([ev]))
        assert exc.value.code == "INVALID_EVIDENCE_REFERENCE", section


def test_partial_evidence_caps_confidence_and_populates_missing():
    good = _item("collected", "alarm_metadata")
    bad = _item("failed", "alarm_history")
    validated = parse_and_validate_report(
        _report_json([good.id], confidence="high"),
        _ctx([good, bad], "partial"),
    )
    assert validated.grounding_status == "verified_limited"
    assert validated.report.overall_confidence == "medium"
    assert validated.report.impact_assessment.confidence == "medium"
    assert any("aws.cloudwatch.alarm_history (failed)" in m for m in validated.report.missing_evidence)
    assert validated.report.limitations


def test_zero_evidence_forbids_facts_and_caps_confidence():
    validated = parse_and_validate_report(
        _report_json([], confidence="high"),
        _ctx([], "missing"),
    )
    assert validated.grounding_status == "verified_limited"
    assert validated.report.overall_confidence == "insufficient_evidence"
    assert validated.report.impact_assessment.confidence == "insufficient_evidence"
    assert validated.report.impact_assessment.severity_assessment == "unknown"
    assert validated.report.limitations


def test_report_too_large_is_immediately_terminal_not_schema_retryable():
    ev = _item("collected")
    with pytest.raises(ResponseTooLargeError) as exc:
        parse_and_validate_report(_report_json([ev.id], summary="x" * 200), _ctx([ev]), max_report_bytes=120)
    assert exc.value.code == "REPORT_TOO_LARGE"


def test_malformed_json_and_extra_keys_raise_output_schema_error():
    ev = _item("collected")
    with pytest.raises(OutputSchemaError) as exc_json:
        parse_and_validate_report("{not-json", _ctx([ev]))
    assert exc_json.value.code == "INVALID_JSON"

    with pytest.raises(OutputSchemaError) as exc_extra:
        parse_and_validate_report(
            _report_json([ev.id], extra={"execute_command": "rm -rf /"}),
            _ctx([ev]),
        )
    assert exc_extra.value.code == "INVALID_OUTPUT_SCHEMA"
