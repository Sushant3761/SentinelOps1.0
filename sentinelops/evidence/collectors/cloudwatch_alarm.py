"""Read-only AWS CloudWatch collectors with lazy boto3 import and injected client support."""

from datetime import datetime, timezone
from typing import Any

from sentinelops.evidence.contracts import (
    CollectedEvidenceDraft,
    CollectionContext,
    CollectionLimits,
    CollectionTimeoutError,
    PermanentCollectionError,
    RetryableCollectionError,
)
from sentinelops.evidence.sanitizer import sanitize_payload, sanitize_text

_RETRYABLE_ERROR_CODES = frozenset(
    {
        "Throttling",
        "ThrottlingException",
        "RequestLimitExceeded",
        "TooManyRequestsException",
        "ServiceUnavailable",
        "InternalServiceError",
        "InternalFailure",
        "RequestTimeout",
        "RequestTimeoutException",
    }
)

_PERMANENT_ERROR_CODES = frozenset(
    {
        "AccessDenied",
        "AccessDeniedException",
        "UnauthorizedOperation",
        "InvalidParameterValue",
        "InvalidParameterCombination",
        "ValidationError",
        "ValidationException",
        "ResourceNotFound",
        "ResourceNotFoundException",
    }
)


def _make_cloudwatch_client(region: str, timeout_seconds: float):
    """Lazily construct a read-only boto3 CloudWatch client with bounded timeouts."""
    import boto3
    from botocore.config import Config

    config = Config(
        region_name=region,
        connect_timeout=max(1.0, min(timeout_seconds, 10.0)),
        read_timeout=max(1.0, timeout_seconds),
        retries={"max_attempts": 1, "mode": "standard"},
    )
    return boto3.client("cloudwatch", region_name=region, config=config)


def _classify_error(exc: Exception, operation: str) -> Exception:
    """Map SDK/runtime exceptions into typed retryable or permanent errors."""
    if isinstance(exc, (RetryableCollectionError, PermanentCollectionError)):
        return exc
    if isinstance(exc, TimeoutError):
        return CollectionTimeoutError(f"{operation} timed out")
    if isinstance(exc, ConnectionError):
        return RetryableCollectionError("NETWORK_ERROR", f"{operation} network failure")

    # Handle botocore ClientError shape without requiring boto3 import at module load.
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        error = response.get("Error") or {}
        code = str(error.get("Code", "AWS_ERROR"))[:64]
        status_code = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        safe_msg, _ = sanitize_text(str(error.get("Message", f"{operation} failed")), 512)
        if code in _RETRYABLE_ERROR_CODES or (isinstance(status_code, int) and status_code >= 500):
            return RetryableCollectionError(code, safe_msg)
        if code in _PERMANENT_ERROR_CODES or (isinstance(status_code, int) and 400 <= status_code < 500):
            return PermanentCollectionError(code, safe_msg)
        return RetryableCollectionError(code, safe_msg)

    exc_name = type(exc).__name__
    if "Timeout" in exc_name:
        return CollectionTimeoutError(f"{operation} timed out")
    if "Endpoint" in exc_name or "Connection" in exc_name:
        return RetryableCollectionError("NETWORK_ERROR", f"{operation} connection failure")
    safe_msg, _ = sanitize_text(f"{operation} failed ({exc_name})", 512)
    return RetryableCollectionError("COLLECTOR_ERROR", safe_msg)


def _validate_alarm_arn(arn: str, context: CollectionContext) -> None:
    if not arn:
        return
    parts = arn.split(":", 5)
    if len(parts) < 6 or parts[0] != "arn" or parts[2] != "cloudwatch":
        raise PermanentCollectionError("INVALID_ARN", "Alarm ARN is malformed")
    if parts[3] and parts[3] != context.region:
        raise PermanentCollectionError("CROSS_REGION_ARN", "Alarm ARN region does not match incident")
    if parts[4] and parts[4] != context.account_id:
        raise PermanentCollectionError("CROSS_ACCOUNT_ARN", "Alarm ARN account does not match incident")


def _extract_request_id(response: dict[str, Any]) -> str | None:
    meta = response.get("ResponseMetadata")
    if isinstance(meta, dict) and meta.get("RequestId"):
        return str(meta["RequestId"])[:128]
    return None


def _iso_utc(value: Any) -> str | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc).isoformat()
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, str):
        return value[:64]
    return None


class _CloudWatchCollectorBase:
    provider = "aws"
    version = "1.0"

    def __init__(self, *, client=None, region: str = "us-east-1", allowed_accounts=(), allowed_regions=()) -> None:
        self._client = client
        self._region = region
        self._allowed_accounts = frozenset(allowed_accounts)
        self._allowed_regions = frozenset(allowed_regions)

    def supports(self, context: CollectionContext) -> bool:
        if context.event_source != "aws.cloudwatch":
            return False
        if self._allowed_accounts and context.account_id not in self._allowed_accounts:
            return False
        if self._allowed_regions and context.region not in self._allowed_regions:
            return False
        return True

    def _get_client(self, context: CollectionContext, limits: CollectionLimits):
        if self._client is not None:
            return self._client
        return _make_cloudwatch_client(context.region or self._region, limits.timeout_seconds)

    def _provenance(self, context: CollectionContext, api_operation: str, response: dict[str, Any]) -> dict[str, Any]:
        prov: dict[str, Any] = {
            "account_id": context.account_id,
            "region": context.region,
            "api_operation": api_operation,
            "schema_version": 1,
        }
        req_id = _extract_request_id(response)
        if req_id:
            prov["request_id"] = req_id
        return prov


class CloudWatchAlarmMetadataCollector(_CloudWatchCollectorBase):
    collector_id = "aws.cloudwatch.alarm_metadata"
    evidence_type = "alarm_metadata"

    def collect(
        self, context: CollectionContext, limits: CollectionLimits
    ) -> list[CollectedEvidenceDraft]:
        _validate_alarm_arn(context.resource_ref, context)
        client = self._get_client(context, limits)
        try:
            response = client.describe_alarms(AlarmNames=[context.alarm_name])
        except Exception as exc:
            raise _classify_error(exc, "cloudwatch:DescribeAlarms") from exc

        if not isinstance(response, dict):
            raise PermanentCollectionError("MALFORMED_RESPONSE", "DescribeAlarms returned non-dict response")

        alarms = response.get("MetricAlarms") or []
        if not isinstance(alarms, list):
            raise PermanentCollectionError("MALFORMED_RESPONSE", "MetricAlarms must be a list")

        if not alarms:
            return [
                CollectedEvidenceDraft(
                    evidence_type=self.evidence_type,
                    provider=self.provider,
                    collector_id=self.collector_id,
                    collector_version=self.version,
                    resource_ref=context.resource_ref,
                    observation_start=context.window_start,
                    observation_end=context.window_end,
                    status="empty",
                    payload={"alarm_name": context.alarm_name, "found": False},
                    provenance=self._provenance(context, "cloudwatch:DescribeAlarms", response),
                )
            ]

        alarm = alarms[0]
        if not isinstance(alarm, dict):
            raise PermanentCollectionError("MALFORMED_RESPONSE", "Alarm entry must be a dict")

        alarm_arn = str(alarm.get("AlarmArn") or context.resource_ref)
        _validate_alarm_arn(alarm_arn, context)

        dimensions = []
        raw_dims = alarm.get("Dimensions") or []
        if isinstance(raw_dims, list):
            for dim in raw_dims[: limits.max_items]:
                if isinstance(dim, dict) and dim.get("Name") and dim.get("Value") is not None:
                    dimensions.append({"Name": str(dim["Name"]), "Value": str(dim["Value"])})

        metric_descriptor: dict[str, Any] | None = None
        if alarm.get("Namespace") and alarm.get("MetricName"):
            metric_descriptor = {
                "namespace": str(alarm["Namespace"]),
                "metric_name": str(alarm["MetricName"]),
                "dimensions": dimensions,
                "statistic": str(alarm.get("Statistic") or "Average"),
                "period": int(alarm.get("Period") or 60),
            }

        raw_payload = {
            "found": True,
            "alarm_name": alarm.get("AlarmName", context.alarm_name),
            "alarm_arn": alarm_arn,
            "alarm_description": alarm.get("AlarmDescription", ""),
            "state_value": alarm.get("StateValue"),
            "state_reason": alarm.get("StateReason", ""),
            "state_updated_at": _iso_utc(alarm.get("StateUpdatedTimestamp")),
            "comparison_operator": alarm.get("ComparisonOperator"),
            "threshold": alarm.get("Threshold"),
            "evaluation_periods": alarm.get("EvaluationPeriods"),
            "datapoints_to_alarm": alarm.get("DatapointsToAlarm"),
            "metric": metric_descriptor,
        }
        payload, truncated = sanitize_payload(raw_payload, limits)
        return [
            CollectedEvidenceDraft(
                evidence_type=self.evidence_type,
                provider=self.provider,
                collector_id=self.collector_id,
                collector_version=self.version,
                resource_ref=alarm_arn,
                observation_start=context.window_start,
                observation_end=context.window_end,
                status="collected",
                payload=payload,
                truncated=truncated,
                provenance=self._provenance(context, "cloudwatch:DescribeAlarms", response),
            )
        ]


class CloudWatchMetricObservationsCollector(_CloudWatchCollectorBase):
    collector_id = "aws.cloudwatch.metric_observations"
    evidence_type = "metric_observations"

    def collect(
        self, context: CollectionContext, limits: CollectionLimits
    ) -> list[CollectedEvidenceDraft]:
        _validate_alarm_arn(context.resource_ref, context)
        metric = context.shared_data.get("alarm_metric")
        if not isinstance(metric, dict) or not metric.get("namespace") or not metric.get("metric_name"):
            raise PermanentCollectionError(
                "MISSING_METRIC_CONFIG",
                "Metric metadata is unavailable for metric observation collection",
            )

        period = max(60, min(int(metric.get("period") or 60), 3600))
        dimensions = [
            {"Name": str(d["Name"]), "Value": str(d["Value"])}
            for d in (metric.get("dimensions") or [])
            if isinstance(d, dict) and d.get("Name") and d.get("Value") is not None
        ]
        query = {
            "Id": "alarm_metric",
            "MetricStat": {
                "Metric": {
                    "Namespace": str(metric["namespace"]),
                    "MetricName": str(metric["metric_name"]),
                    "Dimensions": dimensions,
                },
                "Period": period,
                "Stat": str(metric.get("statistic") or "Average"),
            },
            "ReturnData": True,
        }

        client = self._get_client(context, limits)
        try:
            response = client.get_metric_data(
                MetricDataQueries=[query],
                StartTime=context.window_start,
                EndTime=context.window_end,
                MaxDatapoints=min(limits.max_items, 100),
            )
        except Exception as exc:
            raise _classify_error(exc, "cloudwatch:GetMetricData") from exc

        if not isinstance(response, dict):
            raise PermanentCollectionError("MALFORMED_RESPONSE", "GetMetricData returned non-dict response")

        results = response.get("MetricDataResults") or []
        if not isinstance(results, list):
            raise PermanentCollectionError("MALFORMED_RESPONSE", "MetricDataResults must be a list")

        datapoints: list[dict[str, Any]] = []
        if results and isinstance(results[0], dict):
            timestamps = results[0].get("Timestamps") or []
            values = results[0].get("Values") or []
            for ts, val in list(zip(timestamps, values))[: limits.max_items]:
                datapoints.append({"timestamp": _iso_utc(ts), "value": float(val)})

        raw_payload = {
            "namespace": metric["namespace"],
            "metric_name": metric["metric_name"],
            "statistic": metric.get("statistic") or "Average",
            "period": period,
            "dimensions": dimensions,
            "datapoint_count": len(datapoints),
            "datapoints": datapoints,
        }
        payload, truncated = sanitize_payload(raw_payload, limits)
        return [
            CollectedEvidenceDraft(
                evidence_type=self.evidence_type,
                provider=self.provider,
                collector_id=self.collector_id,
                collector_version=self.version,
                resource_ref=context.resource_ref,
                observation_start=context.window_start,
                observation_end=context.window_end,
                status="collected" if datapoints else "empty",
                payload=payload,
                truncated=truncated,
                provenance=self._provenance(context, "cloudwatch:GetMetricData", response),
            )
        ]


class CloudWatchAlarmHistoryCollector(_CloudWatchCollectorBase):
    collector_id = "aws.cloudwatch.alarm_history"
    evidence_type = "alarm_history"

    def collect(
        self, context: CollectionContext, limits: CollectionLimits
    ) -> list[CollectedEvidenceDraft]:
        _validate_alarm_arn(context.resource_ref, context)
        client = self._get_client(context, limits)
        try:
            response = client.describe_alarm_history(
                AlarmName=context.alarm_name,
                HistoryItemType="StateUpdate",
                StartDate=context.window_start,
                EndDate=context.window_end,
                MaxRecords=min(limits.max_items, 100),
            )
        except Exception as exc:
            raise _classify_error(exc, "cloudwatch:DescribeAlarmHistory") from exc

        if not isinstance(response, dict):
            raise PermanentCollectionError(
                "MALFORMED_RESPONSE", "DescribeAlarmHistory returned non-dict response"
            )

        raw_items = response.get("AlarmHistoryItems") or []
        if not isinstance(raw_items, list):
            raise PermanentCollectionError("MALFORMED_RESPONSE", "AlarmHistoryItems must be a list")

        events: list[dict[str, Any]] = []
        for item in raw_items[: limits.max_items]:
            if not isinstance(item, dict):
                continue
            events.append(
                {
                    "timestamp": _iso_utc(item.get("Timestamp")),
                    "history_item_type": item.get("HistoryItemType"),
                    "history_summary": item.get("HistorySummary", ""),
                }
            )

        raw_payload = {
            "alarm_name": context.alarm_name,
            "event_count": len(events),
            "events": events,
        }
        payload, truncated = sanitize_payload(raw_payload, limits)
        return [
            CollectedEvidenceDraft(
                evidence_type=self.evidence_type,
                provider=self.provider,
                collector_id=self.collector_id,
                collector_version=self.version,
                resource_ref=context.resource_ref,
                observation_start=context.window_start,
                observation_end=context.window_end,
                status="collected" if events else "empty",
                payload=payload,
                truncated=truncated,
                provenance=self._provenance(context, "cloudwatch:DescribeAlarmHistory", response),
            )
        ]


def build_default_cloudwatch_collectors(
    *,
    client=None,
    region: str = "us-east-1",
    allowed_accounts=(),
    allowed_regions=(),
) -> list[_CloudWatchCollectorBase]:
    return [
        CloudWatchAlarmMetadataCollector(
            client=client,
            region=region,
            allowed_accounts=allowed_accounts,
            allowed_regions=allowed_regions,
        ),
        CloudWatchMetricObservationsCollector(
            client=client,
            region=region,
            allowed_accounts=allowed_accounts,
            allowed_regions=allowed_regions,
        ),
        CloudWatchAlarmHistoryCollector(
            client=client,
            region=region,
            allowed_accounts=allowed_accounts,
            allowed_regions=allowed_regions,
        ),
    ]
