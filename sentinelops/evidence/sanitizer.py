"""Sanitization, secret redaction, truncation, and payload-size enforcement."""

import json
import re
from typing import Any

from sentinelops.evidence.contracts import CollectionLimits

# Strip ASCII control characters except tab/newline/carriage return.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Best-effort defense-in-depth redaction for secret-like strings in untrusted cloud text.
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"ASIA[0-9A-Z]{16}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9_]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)(aws_secret_access_key|password|secret|token|api[_-]?key)\s*[:=]\s*['\"]?[^\s'\";,]+"),
)

_SENSITIVE_KEYS = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "token",
        "access_key",
        "secret_key",
        "aws_secret_access_key",
        "aws_session_token",
        "authorization",
        "api_key",
        "apikey",
    }
)


def sanitize_text(value: str, max_length: int = 1024) -> tuple[str, bool]:
    """Strip control characters, redact secret-like patterns, and bound length."""
    cleaned = _CONTROL_CHARS_RE.sub("", value)
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    if len(cleaned) > max_length:
        return cleaned[:max_length], True
    return cleaned, False


def _sanitize_value(value: Any, limits: CollectionLimits, depth: int = 0) -> tuple[Any, bool]:
    if depth > 8:
        return "[TRUNCATED_DEPTH]", True
    if value is None or isinstance(value, (bool, int, float)):
        return value, False
    if isinstance(value, str):
        return sanitize_text(value, limits.max_string_length)
    if isinstance(value, list):
        truncated = len(value) > limits.max_items
        out = []
        for item in value[: limits.max_items]:
            clean, child_trunc = _sanitize_value(item, limits, depth + 1)
            out.append(clean)
            truncated = truncated or child_trunc
        return out, truncated
    if isinstance(value, dict):
        truncated = False
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= limits.max_items * 4:
                truncated = True
                break
            key, key_trunc = sanitize_text(str(k), 128)
            truncated = truncated or key_trunc
            if key.lower() in _SENSITIVE_KEYS:
                out[key] = "[REDACTED]"
                continue
            clean, val_trunc = _sanitize_value(v, limits, depth + 1)
            out[key] = clean
            truncated = truncated or val_trunc
        return out, truncated
    return sanitize_text(str(value), limits.max_string_length)


def sanitize_payload(payload: dict[str, Any], limits: CollectionLimits) -> tuple[dict[str, Any], bool]:
    """Sanitize a dict payload and enforce max_payload_bytes (default 64 KiB)."""
    cleaned, truncated = _sanitize_value(payload, limits)
    if not isinstance(cleaned, dict):
        cleaned = {"value": cleaned}
        truncated = True
    encoded = json.dumps(cleaned, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    if len(encoded) <= limits.max_payload_bytes:
        return cleaned, truncated

    # Progressively shrink largest list values before falling back to a summary stub.
    shrunk = dict(cleaned)
    for key, val in list(shrunk.items()):
        if isinstance(val, list) and len(val) > 1:
            while len(val) > 1:
                val = val[: len(val) // 2]
                shrunk[key] = val
                encoded = json.dumps(shrunk, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
                if len(encoded) <= limits.max_payload_bytes:
                    return shrunk, True

    return {"truncated": True, "original_bytes": len(encoded), "keys": sorted(cleaned.keys())[:50]}, True
