from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from sentinelops.evidence.contracts import CollectionContext
from sentinelops.evidence.registry import CollectorRegistry


class _StubCollector:
    def __init__(self, collector_id: str, supported_source: str = "aws.cloudwatch"):
        self.collector_id = collector_id
        self.version = "1.0"
        self.evidence_type = "stub"
        self.provider = "aws"
        self._supported = supported_source

    def supports(self, context: CollectionContext) -> bool:
        return context.event_source == self._supported

    def collect(self, context, limits):
        return []


def _ctx(source: str = "aws.cloudwatch") -> CollectionContext:
    now = datetime(2026, 11, 3, 14, 32, 18, tzinfo=timezone.utc)
    return CollectionContext(
        incident_id=uuid4(),
        run_id=uuid4(),
        event_record_id=uuid4(),
        event_id="evt-1",
        event_source=source,
        account_id="123456789012",
        region="us-east-1",
        alarm_name="a",
        resource_ref="arn:aws:cloudwatch:us-east-1:123456789012:alarm:a",
        occurred_at=now,
        window_start=now - timedelta(minutes=60),
        window_end=now + timedelta(minutes=10),
        correlation_id="corr-1",
    )


def test_registry_registers_and_selects_in_sorted_order():
    reg = CollectorRegistry()
    reg.register(_StubCollector("z.collector"))
    reg.register(_StubCollector("a.collector"))
    reg.register(_StubCollector("other.source", supported_source="custom.source"))

    selected = reg.select(_ctx("aws.cloudwatch"))
    assert [c.collector_id for c in selected] == ["a.collector", "z.collector"]


def test_registry_rejects_duplicate_and_empty_ids():
    reg = CollectorRegistry()
    reg.register(_StubCollector("a.collector"))
    with pytest.raises(ValueError, match="already registered"):
        reg.register(_StubCollector("a.collector"))
    with pytest.raises(ValueError, match="non-empty"):
        reg.register(_StubCollector("   "))


def test_registry_respects_enabled_allowlist_and_unsupported_sources():
    reg = CollectorRegistry(enabled_collector_ids=["b.collector"])
    reg.register(_StubCollector("a.collector"))
    reg.register(_StubCollector("b.collector"))

    assert [c.collector_id for c in reg.select(_ctx())] == ["b.collector"]
    assert reg.select(_ctx("unsupported.source")) == []
