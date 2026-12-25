"""Convert validated provider payloads into provider-neutral events."""

from typing import Any

from sentinelops.ingestion.schemas import CloudWatchAlarmEvent, NormalizedOperationalEvent


def normalize_cloudwatch_event(raw: dict[str, Any]) -> NormalizedOperationalEvent:
    event = CloudWatchAlarmEvent.model_validate(raw)
    detail = event.detail
    alarm_name = detail.get("alarmName")
    state = detail.get("state")
    if not isinstance(alarm_name, str) or not alarm_name.strip():
        raise ValueError("detail.alarmName is required")
    if not isinstance(state, dict) or not isinstance(state.get("value"), str):
        raise ValueError("detail.state.value is required")
    state_value = state["value"]
    if state_value not in {"ALARM", "OK", "INSUFFICIENT_DATA"}:
        raise ValueError(f"unsupported CloudWatch alarm state: {state_value}")
    reason = state.get("reason", "")
    if not isinstance(reason, str):
        raise ValueError("detail.state.reason must be a string")
    severity = "critical" if state_value == "ALARM" else "low" if state_value == "OK" else "unknown"
    metadata = {"alarm_state": state_value, "resources": event.resources}
    return NormalizedOperationalEvent(
        event_id=event.id,
        source=event.source,
        account_id=event.account,
        region=event.region,
        alarm_name=alarm_name,
        resource_identifier=event.resources[0],
        severity=severity,
        occurred_at=event.time,
        description=reason,
        metadata=metadata,
    )
