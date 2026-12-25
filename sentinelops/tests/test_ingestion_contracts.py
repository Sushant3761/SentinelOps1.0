import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from sentinelops.ingestion.api import deduplication_key
from sentinelops.ingestion.normalizer import normalize_cloudwatch_event
from sentinelops.ingestion.schemas import CloudWatchAlarmEvent

FIXTURE = Path(__file__).parent / "fixtures" / "cloudwatch_alarm.json"


@pytest.fixture
def payload():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_valid_alarm_contract(payload):
    assert CloudWatchAlarmEvent.model_validate(payload).account == "123456789012"


def test_missing_required_field(payload):
    del payload["account"]
    with pytest.raises(ValidationError):
        CloudWatchAlarmEvent.model_validate(payload)


def test_invalid_account_id(payload):
    payload["account"] = "123"
    with pytest.raises(ValidationError, match="12 digits"):
        CloudWatchAlarmEvent.model_validate(payload)


def test_unsupported_event_type(payload):
    payload["detail-type"] = "Other event"
    with pytest.raises(ValidationError):
        CloudWatchAlarmEvent.model_validate(payload)


def test_invalid_timestamp(payload):
    payload["time"] = "not time"
    with pytest.raises(ValidationError):
        CloudWatchAlarmEvent.model_validate(payload)


def test_missing_resource(payload):
    payload["resources"] = []
    with pytest.raises(ValidationError):
        CloudWatchAlarmEvent.model_validate(payload)


def test_normalization(payload):
    event = normalize_cloudwatch_event(payload)
    assert event.alarm_name == "payments-api-5xx-rate"
    assert event.severity == "critical"


def test_dedupe_key_is_repeatable(payload):
    event = normalize_cloudwatch_event(payload)
    assert deduplication_key(event) == deduplication_key(event)


def test_unsupported_alarm_state(payload):
    payload["detail"]["state"]["value"] = "PAUSED"
    with pytest.raises(ValueError, match="unsupported"):
        normalize_cloudwatch_event(payload)
