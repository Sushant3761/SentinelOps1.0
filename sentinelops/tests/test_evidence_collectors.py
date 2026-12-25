from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from sentinelops.evidence.collectors.cloudwatch_alarm import (
    CloudWatchAlarmHistoryCollector,
    CloudWatchAlarmMetadataCollector,
    CloudWatchMetricObservationsCollector,
)
from sentinelops.evidence.contracts import (
    CollectionContext,
    CollectionLimits,
    CollectionTimeoutError,
    PermanentCollectionError,
    RetryableCollectionError,
)


class _FakeClientError(Exception):
    def __init__(self, code: str, message: str, status_code: int):
        super().__init__(message)
        self.response = {
            "Error": {"Code": code, "Message": message},
            "ResponseMetadata": {"HTTPStatusCode": status_code, "RequestId": "req-1"},
        }


class _FakeCloudWatch:
    def __init__(self, *, describe_alarms=None, get_metric_data=None, describe_alarm_history=None):
        self._describe = describe_alarms
        self._metrics = get_metric_data
        self._history = describe_alarm_history

    def describe_alarms(self, **_kwargs):
        if isinstance(self._describe, Exception):
            raise self._describe
        return self._describe

    def get_metric_data(self, **_kwargs):
        if isinstance(self._metrics, Exception):
            raise self._metrics
        return self._metrics

    def describe_alarm_history(self, **_kwargs):
        if isinstance(self._history, Exception):
            raise self._history
        return self._history


def _ctx(**overrides) -> CollectionContext:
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


def test_alarm_metadata_collector_success_and_empty():
    client = _FakeCloudWatch(
        describe_alarms={
            "MetricAlarms": [
                {
                    "AlarmName": "payments-5xx",
                    "AlarmArn": "arn:aws:cloudwatch:us-east-1:123456789012:alarm:payments-5xx",
                    "AlarmDescription": "5xx rate alarm",
                    "StateValue": "ALARM",
                    "StateReason": "Threshold crossed password=hidden",
                    "Namespace": "AWS/ApplicationELB",
                    "MetricName": "HTTPCode_Target_5XX_Count",
                    "Dimensions": [{"Name": "LoadBalancer", "Value": "app/pay/123"}],
                    "Statistic": "Sum",
                    "Period": 60,
                    "Threshold": 5.0,
                    "ComparisonOperator": "GreaterThanThreshold",
                    "EvaluationPeriods": 2,
                }
            ],
            "ResponseMetadata": {"RequestId": "req-abc"},
        }
    )
    drafts = CloudWatchAlarmMetadataCollector(client=client).collect(_ctx(), CollectionLimits())
    assert len(drafts) == 1
    assert drafts[0].status == "collected"
    assert drafts[0].payload["metric"]["namespace"] == "AWS/ApplicationELB"
    assert "hidden" not in drafts[0].payload["state_reason"]
    assert drafts[0].provenance["request_id"] == "req-abc"

    empty_drafts = CloudWatchAlarmMetadataCollector(
        client=_FakeCloudWatch(describe_alarms={"MetricAlarms": []})
    ).collect(_ctx(), CollectionLimits())
    assert empty_drafts[0].status == "empty"


def test_metric_observations_collector_success_and_missing_config():
    now = datetime(2026, 11, 3, 14, 30, 0, tzinfo=timezone.utc)
    ctx = _ctx(
        shared_data={
            "alarm_metric": {
                "namespace": "AWS/ApplicationELB",
                "metric_name": "HTTPCode_Target_5XX_Count",
                "dimensions": [{"Name": "LoadBalancer", "Value": "app/pay/123"}],
                "statistic": "Sum",
                "period": 60,
            }
        }
    )
    client = _FakeCloudWatch(
        get_metric_data={
            "MetricDataResults": [{"Timestamps": [now], "Values": [12.0]}],
            "ResponseMetadata": {"RequestId": "req-m"},
        }
    )
    drafts = CloudWatchMetricObservationsCollector(client=client).collect(ctx, CollectionLimits())
    assert drafts[0].status == "collected"
    assert drafts[0].payload["datapoint_count"] == 1
    assert drafts[0].payload["datapoints"][0]["value"] == 12.0

    with pytest.raises(PermanentCollectionError, match="Metric metadata"):
        CloudWatchMetricObservationsCollector(client=client).collect(_ctx(), CollectionLimits())


def test_alarm_history_collector_success_and_bounds():
    now = datetime(2026, 11, 3, 14, 31, 0, tzinfo=timezone.utc)
    client = _FakeCloudWatch(
        describe_alarm_history={
            "AlarmHistoryItems": [
                {"Timestamp": now, "HistoryItemType": "StateUpdate", "HistorySummary": f"state-{i}"}
                for i in range(10)
            ],
            "ResponseMetadata": {"RequestId": "req-h"},
        }
    )
    drafts = CloudWatchAlarmHistoryCollector(client=client).collect(
        _ctx(), CollectionLimits(max_items=3)
    )
    assert drafts[0].status == "collected"
    assert drafts[0].payload["event_count"] == 3


def test_collectors_classify_errors_and_block_cross_account_arn():
    with pytest.raises(PermanentCollectionError) as exc:
        CloudWatchAlarmMetadataCollector(client=_FakeCloudWatch()).collect(
            _ctx(resource_ref="arn:aws:cloudwatch:us-east-1:999999999999:alarm:other"),
            CollectionLimits(),
        )
    assert exc.value.code == "CROSS_ACCOUNT_ARN"

    with pytest.raises(RetryableCollectionError) as exc_retry:
        CloudWatchAlarmHistoryCollector(
            client=_FakeCloudWatch(
                describe_alarm_history=_FakeClientError("Throttling", "Rate exceeded", 429)
            )
        ).collect(_ctx(), CollectionLimits())
    assert exc_retry.value.code == "Throttling"

    with pytest.raises(PermanentCollectionError) as exc_perm:
        CloudWatchAlarmMetadataCollector(
            client=_FakeCloudWatch(
                describe_alarms=_FakeClientError("AccessDenied", "Not allowed", 403)
            )
        ).collect(_ctx(), CollectionLimits())
    assert exc_perm.value.code == "AccessDenied"

    with pytest.raises(CollectionTimeoutError):
        CloudWatchAlarmHistoryCollector(
            client=_FakeCloudWatch(describe_alarm_history=TimeoutError("boom"))
        ).collect(_ctx(), CollectionLimits())


def test_boto3_is_not_imported_when_client_injected():
    import sys

    # Confirm collector works cleanly without importing boto3.
    before = "boto3" in sys.modules
    CloudWatchAlarmHistoryCollector(
        client=_FakeCloudWatch(describe_alarm_history={"AlarmHistoryItems": []})
    ).collect(_ctx(), CollectionLimits())
    assert ("boto3" in sys.modules) == before
