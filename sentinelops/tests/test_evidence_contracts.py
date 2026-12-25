from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from pydantic import ValidationError

from sentinelops.evidence.contracts import (
    CollectedEvidenceDraft,
    CollectionContext,
    CollectionLimits,
    NormalizedEvidenceItem,
    canonical_payload_hash,
    evidence_dedupe_key,
    run_idempotency_key,
)
from sentinelops.evidence.sanitizer import sanitize_payload, sanitize_text
from sentinelops.evidence.settings import EvidenceConfigurationError, EvidenceSettings


def _context(**overrides):
    now = datetime(2026, 11, 3, 14, 32, 18, tzinfo=timezone.utc)
    data = {
        "incident_id": uuid4(),
        "run_id": uuid4(),
        "event_record_id": uuid4(),
        "event_id": "evt-1",
        "event_source": "aws.cloudwatch",
        "account_id": "123456789012",
        "region": "us-east-1",
        "alarm_name": "payments-5xx",
        "resource_ref": "arn:aws:cloudwatch:us-east-1:123456789012:alarm:payments-5xx",
        "occurred_at": now,
        "window_start": now - timedelta(minutes=60),
        "window_end": now + timedelta(minutes=10),
        "correlation_id": "corr-1",
    }
    data.update(overrides)
    return CollectionContext(**data)


def test_evidence_settings_defaults_to_disabled():
    cfg = EvidenceSettings.from_env({})
    assert cfg.backend == "disabled"
    assert cfg.max_payload_bytes == 65536
    assert cfg.collector_timeout_seconds == 10.0


def test_evidence_settings_rejects_invalid_values():
    with pytest.raises(EvidenceConfigurationError):
        EvidenceSettings.from_env({"SENTINELOPS_EVIDENCE_BACKEND": "magic"})
    with pytest.raises(EvidenceConfigurationError):
        EvidenceSettings.from_env({"SENTINELOPS_EVIDENCE_MAX_PAYLOAD_BYTES": "10"})
    with pytest.raises(EvidenceConfigurationError):
        EvidenceSettings.from_env(
            {
                "SENTINELOPS_EVIDENCE_TIMEOUT_SECONDS": "20",
                "SENTINELOPS_EVIDENCE_TOTAL_TIMEOUT_SECONDS": "10",
            }
        )


def test_context_validation_checks_account_and_window():
    with pytest.raises(ValidationError):
        _context(account_id="not-12-digits")
    now = datetime(2026, 11, 3, 14, 32, 18, tzinfo=timezone.utc)
    with pytest.raises(ValidationError):
        _context(window_start=now, window_end=now - timedelta(minutes=1))


def test_context_rejects_naive_timestamp():
    with pytest.raises(ValidationError):
        _context(occurred_at=datetime(2026, 11, 3, 14, 32, 18))


def test_payload_hash_and_dedupe_keys_are_deterministic():
    ctx = _context()
    h1 = canonical_payload_hash({"b": 2, "a": 1})
    h2 = canonical_payload_hash({"a": 1, "b": 2})
    assert h1 == h2 and len(h1) == 64

    k1 = evidence_dedupe_key(
        incident_id=ctx.incident_id,
        event_record_id=ctx.event_record_id,
        collector_id="aws.cloudwatch.alarm_metadata",
        collector_version="1.0",
        resource_ref=ctx.resource_ref,
        observation_start=ctx.window_start,
        observation_end=ctx.window_end,
    )
    k2 = evidence_dedupe_key(
        incident_id=ctx.incident_id,
        event_record_id=ctx.event_record_id,
        collector_id="aws.cloudwatch.alarm_metadata",
        collector_version="1.0",
        resource_ref=ctx.resource_ref,
        observation_start=ctx.window_start,
        observation_end=ctx.window_end,
    )
    assert k1 == k2

    r1 = run_idempotency_key(
        incident_id=ctx.incident_id,
        event_record_id=ctx.event_record_id,
        collector_ids=["b", "a"],
        lookback_minutes=60,
        lookahead_minutes=10,
    )
    r2 = run_idempotency_key(
        incident_id=ctx.incident_id,
        event_record_id=ctx.event_record_id,
        collector_ids=["a", "b"],
        lookback_minutes=60,
        lookahead_minutes=10,
    )
    assert r1 == r2


def test_sanitizer_strips_control_chars_redacts_secrets_and_bounds_size():
    cleaned, trunc = sanitize_text("ok\x00bad password=supersecret AKIAIOSFODNN7EXAMPLE", 200)
    assert "\x00" not in cleaned
    assert "supersecret" not in cleaned
    assert "AKIAIOSFODNN7EXAMPLE" not in cleaned
    assert "[REDACTED]" in cleaned
    assert trunc is False

    limits = CollectionLimits(max_items=50, max_payload_bytes=1024, max_string_length=256)
    big_payload = {"token": "raw-secret", "items": ["x" * 100 for _ in range(40)]}
    sanitized, was_truncated = sanitize_payload(big_payload, limits)
    assert sanitized["token"] == "[REDACTED]"
    assert was_truncated is True
    import json

    assert len(json.dumps(sanitized, sort_keys=True, separators=(",", ":")).encode("utf-8")) <= 1024


def test_normalized_evidence_item_validates():
    ctx = _context()
    draft = CollectedEvidenceDraft(
        evidence_type="alarm_metadata",
        provider="aws",
        collector_id="aws.cloudwatch.alarm_metadata",
        collector_version="1.0",
        resource_ref=ctx.resource_ref,
        status="collected",
        payload={"alarm_name": ctx.alarm_name},
    )
    item = NormalizedEvidenceItem(
        incident_id=ctx.incident_id,
        run_id=ctx.run_id,
        dedupe_key="a" * 64,
        collected_at=ctx.occurred_at,
        payload_hash=canonical_payload_hash(draft.payload),
        **draft.model_dump(),
    )
    assert item.status == "collected"
