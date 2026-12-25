import time
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from sentinelops.investigation.contracts import (
    EvidenceSnapshot,
    InvestigationContext,
    PermanentProviderError,
    ProviderTimeoutError,
    ResponseTooLargeError,
    RetryableProviderError,
)
from sentinelops.investigation.gateway import DeterministicFakeGateway, invoke_gateway_safely
from sentinelops.investigation.grounding import parse_and_validate_report
from sentinelops.investigation.prompt_builder import build_model_request


def _ctx():
    now = datetime(2026, 11, 3, 14, 32, 18, tzinfo=timezone.utc)
    ev = EvidenceSnapshot(
        id=uuid4(),
        evidence_type="alarm_metadata",
        provider="aws",
        collector_id="aws.cloudwatch.alarm_metadata",
        resource_ref="arn:aws:cloudwatch:us-east-1:123456789012:alarm:a",
        status="collected",
        collected_at=now,
        observation_start=None,
        observation_end=None,
        payload={"alarm_name": "a"},
        payload_hash="p" * 64,
        truncated=False,
        error_code=None,
        error_message=None,
        provenance={"schema_version": 1},
    )
    return InvestigationContext(
        incident_id=uuid4(),
        evidence_run_id=uuid4(),
        evidence_completeness="complete",
        source="aws.cloudwatch",
        account_id="123456789012",
        region="us-east-1",
        alarm_name="a",
        resource_ref=ev.resource_ref,
        severity="critical",
        opened_at=now,
        evidence_items=(ev,),
    )


def test_fake_gateway_produces_valid_grounded_report():
    ctx = _ctx()
    req = build_model_request(ctx, max_prompt_bytes=49152, max_response_bytes=65536, timeout_seconds=5.0)
    resp = invoke_gateway_safely(DeterministicFakeGateway(), req)
    validated = parse_and_validate_report(resp.raw_text, ctx)
    assert validated.grounding_status == "verified"
    assert len(validated.report.observed_facts) == 1
    assert validated.cited_evidence_ids == [str(ctx.evidence_items[0].id)]


def test_invoke_gateway_enforces_response_size_and_timeout():
    ctx = _ctx()
    req = build_model_request(ctx, max_prompt_bytes=49152, max_response_bytes=128, timeout_seconds=0.3)
    with pytest.raises(ResponseTooLargeError):
        invoke_gateway_safely(DeterministicFakeGateway(responses=["x" * 256]), req)

    class _SlowGateway:
        provider_id = "slow"
        model_id = "slow-1"

        def generate(self, _request):
            time.sleep(1.0)
            raise AssertionError("should have timed out")

    with pytest.raises(ProviderTimeoutError):
        invoke_gateway_safely(_SlowGateway(), req)


def test_invoke_gateway_preserves_retryable_and_permanent_errors():
    ctx = _ctx()
    req = build_model_request(ctx, max_prompt_bytes=49152, max_response_bytes=65536, timeout_seconds=5.0)
    with pytest.raises(RetryableProviderError):
        invoke_gateway_safely(
            DeterministicFakeGateway(responses=[RetryableProviderError("RATE_LIMIT", "slow down")]),
            req,
        )
    with pytest.raises(PermanentProviderError):
        invoke_gateway_safely(
            DeterministicFakeGateway(responses=[PermanentProviderError("UNAUTHORIZED", "bad key")]),
            req,
        )
