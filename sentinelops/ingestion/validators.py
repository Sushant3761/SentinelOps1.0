"""Reusable validation primitives for incoming AWS event contracts."""

import re
from datetime import datetime

AWS_ACCOUNT_ID_PATTERN = re.compile(r"^[0-9]{12}$")


def validate_account_id(value: str) -> str:
    if not AWS_ACCOUNT_ID_PATTERN.fullmatch(value):
        raise ValueError("AWS account ID must contain exactly 12 digits")
    return value


def validate_aware_timestamp(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must include a timezone offset")
    return value
