"""Validated inbound and normalized event contracts."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from sentinelops.ingestion.validators import validate_account_id, validate_aware_timestamp

MAX_EXTRA_KEYS = 32
MAX_NESTING_DEPTH = 8
MAX_CONTAINER_ITEMS = 100
MAX_RESOURCES = 20
MAX_RESOURCE_LENGTH = 1024


def validate_nested_bounds(
    value: Any,
    *,
    max_depth: int = MAX_NESTING_DEPTH,
    max_items: int = MAX_CONTAINER_ITEMS,
    _depth: int = 0,
) -> None:
    """Reject deeply nested or overly wide JSON structures before persistence."""
    if _depth > max_depth:
        raise ValueError(f"event payload exceeds maximum nesting depth of {max_depth}")
    if isinstance(value, dict):
        if len(value) > max_items:
            raise ValueError(f"event object exceeds maximum key count of {max_items}")
        for child in value.values():
            validate_nested_bounds(child, max_depth=max_depth, max_items=max_items, _depth=_depth + 1)
    elif isinstance(value, list):
        if len(value) > max_items:
            raise ValueError(f"event list exceeds maximum length of {max_items}")
        for child in value:
            validate_nested_bounds(child, max_depth=max_depth, max_items=max_items, _depth=_depth + 1)


class CloudWatchAlarmEvent(BaseModel):
    """Subset of an EventBridge CloudWatch alarm state-change event."""

    model_config = ConfigDict(extra="allow")

    version: str = Field(min_length=1, max_length=32)
    id: str = Field(min_length=1, max_length=256)
    source: Literal["aws.cloudwatch"]
    account: str
    time: datetime
    region: str = Field(min_length=1, max_length=32)
    resources: list[str] = Field(min_length=1, max_length=MAX_RESOURCES)
    detail_type: Literal["CloudWatch Alarm State Change"] = Field(alias="detail-type")
    detail: dict[str, Any]

    @field_validator("account")
    @classmethod
    def account_is_valid(cls, value: str) -> str:
        return validate_account_id(value)

    @field_validator("time")
    @classmethod
    def time_is_aware(cls, value: datetime) -> datetime:
        return validate_aware_timestamp(value)

    @field_validator("resources")
    @classmethod
    def resources_are_valid(cls, value: list[str]) -> list[str]:
        for resource in value:
            if not resource.strip():
                raise ValueError("resource identifiers must not be empty")
            if len(resource) > MAX_RESOURCE_LENGTH:
                raise ValueError(f"resource identifier must be <= {MAX_RESOURCE_LENGTH} characters")
        return value

    @model_validator(mode="after")
    def extra_and_detail_are_bounded(self) -> "CloudWatchAlarmEvent":
        extra = self.model_extra or {}
        if len(extra) > MAX_EXTRA_KEYS:
            raise ValueError(f"event exceeds maximum extra field count of {MAX_EXTRA_KEYS}")
        validate_nested_bounds(extra)
        validate_nested_bounds(self.detail)
        return self


class NormalizedOperationalEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    event_id: str = Field(min_length=1, max_length=256)
    source: str = Field(min_length=1, max_length=128)
    account_id: str
    region: str = Field(min_length=1, max_length=32)
    alarm_name: str = Field(min_length=1, max_length=256)
    resource_identifier: str = Field(min_length=1, max_length=MAX_RESOURCE_LENGTH)
    severity: Literal["critical", "high", "medium", "low", "unknown"]
    occurred_at: datetime
    description: str = Field(max_length=4096)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("account_id")
    @classmethod
    def account_is_valid(cls, value: str) -> str:
        return validate_account_id(value)

    @field_validator("occurred_at")
    @classmethod
    def time_is_aware(cls, value: datetime) -> datetime:
        return validate_aware_timestamp(value)
