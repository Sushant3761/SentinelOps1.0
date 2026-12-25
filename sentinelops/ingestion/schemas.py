"""Validated inbound and normalized event contracts."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from sentinelops.ingestion.validators import validate_account_id, validate_aware_timestamp


class CloudWatchAlarmEvent(BaseModel):
    """Subset of an EventBridge CloudWatch alarm state-change event."""

    model_config = ConfigDict(extra="allow")

    version: str
    id: str = Field(min_length=1, max_length=256)
    source: Literal["aws.cloudwatch"]
    account: str
    time: datetime
    region: str = Field(min_length=1, max_length=32)
    resources: list[str] = Field(min_length=1)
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
    def resources_are_nonempty(cls, value: list[str]) -> list[str]:
        if any(not resource.strip() for resource in value):
            raise ValueError("resource identifiers must not be empty")
        return value


class NormalizedOperationalEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    event_id: str
    source: str
    account_id: str
    region: str
    alarm_name: str
    resource_identifier: str
    severity: Literal["critical", "high", "medium", "low", "unknown"]
    occurred_at: datetime
    description: str
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("account_id")
    @classmethod
    def account_is_valid(cls, value: str) -> str:
        return validate_account_id(value)

    @field_validator("occurred_at")
    @classmethod
    def time_is_aware(cls, value: datetime) -> datetime:
        return validate_aware_timestamp(value)
