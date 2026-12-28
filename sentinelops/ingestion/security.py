"""API security primitives: scoped API-key auth, body limits, rate limiting, and headers."""

import hashlib
import hmac
import json
import os
import posixpath
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable
from typing import Literal

from fastapi import HTTPException, Request

from sentinelops.config.settings import ApiSecuritySettings

AuthScope = Literal["ingest", "read"]

_HEALTH_PATHS = frozenset({"/health", "/health/live", "/health/ready"})
_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})
_SAFE_CACHE_METHODS = frozenset({"GET", "HEAD"})
_CACHEABLE_STATIC_EXTENSIONS = frozenset({".css", ".js", ".svg"})
_STATIC_CACHE_CONTROL = b"public, max-age=300, stale-while-revalidate=3600"


class AuthHeaderError(ValueError):
    """Raised when auth headers are duplicate, malformed, non-ASCII, or conflicting."""


def _constant_time_equals(a: str, b: str) -> bool:
    """Constant-time string comparison safe for non-ASCII inputs."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def extract_auth_credential(raw_headers: Iterable[tuple[bytes, bytes]]) -> str | None:
    """Extract a single ASCII API key from raw ASGI headers (never query params).

    Rejects duplicate X-API-Key headers, duplicate Authorization headers,
    malformed Authorization headers, non-ASCII values, and conflicting credentials.
    Exception messages never contain credential material.
    """
    x_api_keys: list[str] = []
    auth_headers: list[str] = []
    for raw_name, raw_value in raw_headers:
        name = raw_name.lower()
        if name == b"x-api-key":
            x_api_keys.append(raw_value.decode("latin-1"))
        elif name == b"authorization":
            auth_headers.append(raw_value.decode("latin-1"))

    if len(x_api_keys) > 1:
        raise AuthHeaderError("Duplicate X-API-Key headers")
    if len(auth_headers) > 1:
        raise AuthHeaderError("Duplicate Authorization headers")

    x_key: str | None = None
    if x_api_keys:
        raw_x = x_api_keys[0]
        if not raw_x.isascii():
            raise AuthHeaderError("Invalid X-API-Key header")
        x_key = raw_x.strip()

    bearer_key: str | None = None
    if auth_headers:
        raw_auth = auth_headers[0]
        if not raw_auth.isascii():
            raise AuthHeaderError("Invalid authorization header")
        parts = raw_auth.strip().split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
            raise AuthHeaderError("Invalid authorization header")
        bearer_key = parts[1].strip()

    if x_key is not None and bearer_key is not None:
        if not _constant_time_equals(x_key, bearer_key):
            raise AuthHeaderError("Conflicting API key headers")
        return x_key or None
    if x_key is not None:
        return x_key or None
    return bearer_key


def _extract_presented_key(request: Request) -> str | None:
    """Extract an API key from Request headers, mapping AuthHeaderError to HTTP 401."""
    try:
        return extract_auth_credential(request.headers.raw)
    except AuthHeaderError as exc:
        raise HTTPException(
            status_code=401,
            detail={"message": str(exc)},
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc


def make_auth_dependency(settings: ApiSecuritySettings, required_scope: AuthScope):
    """Build a FastAPI dependency enforcing scoped constant-time API key authentication."""
    expected_key = settings.ingest_api_key if required_scope == "ingest" else settings.read_api_key
    other_key = settings.read_api_key if required_scope == "ingest" else settings.ingest_api_key

    def _verify(request: Request) -> None:
        if not settings.auth_enabled:
            return
        presented = _extract_presented_key(request)
        if not presented:
            raise HTTPException(
                status_code=401,
                detail={"message": "Authentication required"},
                headers={"WWW-Authenticate": "Bearer"},
            )
        if expected_key and _constant_time_equals(presented, expected_key):
            return
        if other_key and _constant_time_equals(presented, other_key):
            raise HTTPException(
                status_code=403,
                detail={"message": "Insufficient API key scope"},
            )
        raise HTTPException(
            status_code=401,
            detail={"message": "Invalid API key"},
            headers={"WWW-Authenticate": "Bearer"},
        )

    return _verify


async def _send_json(send, status_code: int, payload: dict, extra_headers: list[tuple[bytes, bytes]] | None = None) -> None:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers: list[tuple[bytes, bytes]] = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    await send({"type": "http.response.start", "status": status_code, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class RequestBodyLimitMiddleware:
    """Pure ASGI middleware enforcing Content-Length and streamed byte limits."""

    def __init__(self, app, *, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope.get("method", "").upper() not in _BODY_METHODS:
            await self.app(scope, receive, send)
            return

        content_length_values = [
            v.decode("latin-1").strip()
            for k, v in scope.get("headers", [])
            if k.lower() == b"content-length"
        ]
        if content_length_values:
            if len(set(content_length_values)) > 1:
                await _send_json(send, 400, {"detail": {"message": "Conflicting Content-Length headers"}})
                return
            raw_length = content_length_values[0]
            if not (raw_length and raw_length.isascii() and raw_length.isdigit()):
                await _send_json(send, 400, {"detail": {"message": "Invalid Content-Length header"}})
                return
            declared = int(raw_length)
            if declared > self.max_bytes:
                await _send_json(send, 413, {"detail": {"message": "Request body too large"}})
                return

        chunks: list[bytes] = []
        total = 0
        more_body = True
        while more_body:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            total += len(chunk)
            if total > self.max_bytes:
                await _send_json(send, 413, {"detail": {"message": "Request body too large"}})
                return
            chunks.append(chunk)
            more_body = bool(message.get("more_body", False))

        buffered = b"".join(chunks)
        sent = False

        async def _replay_receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": buffered, "more_body": False}
            return {"type": "http.disconnect"}

        await self.app(scope, _replay_receive, send)


class InProcessRateLimiter:
    """Bounded per-process sliding-window rate limiter.

    NOTE: This limiter is strictly per Python process / container instance.
    Effective limits multiply across multiple workers or replicas, and counters
    reset on process restart. It is NOT a distributed rate limiter.
    """

    def __init__(
        self,
        *,
        window_seconds: float = 60.0,
        max_buckets: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
        salt: bytes | None = None,
    ) -> None:
        self._window = window_seconds
        self._max_buckets = max_buckets
        self._clock = clock
        self._salt = salt if salt is not None else os.urandom(32)
        self._lock = threading.Lock()
        self._buckets: OrderedDict[str, deque[float]] = OrderedDict()

    def fingerprint(self, scope: str, identifier: str) -> str:
        """Compute a non-reversible per-process bucket fingerprint (never stores raw keys)."""
        msg = f"{scope}:{identifier}".encode("utf-8")
        return hmac.new(self._salt, msg, hashlib.sha256).hexdigest()[:32]

    def allow(self, bucket_key: str, limit: int) -> tuple[bool, int, int]:
        """Check and record one request. Returns (allowed, remaining, retry_after_seconds)."""
        now = self._clock()
        cutoff = now - self._window
        with self._lock:
            self._evict_expired_if_needed(cutoff)
            timestamps = self._buckets.get(bucket_key)
            if timestamps is None:
                while len(self._buckets) >= self._max_buckets:
                    self._buckets.popitem(last=False)
                timestamps = deque()
                self._buckets[bucket_key] = timestamps
            else:
                self._buckets.move_to_end(bucket_key)

            while timestamps and timestamps[0] <= cutoff:
                timestamps.popleft()

            if len(timestamps) >= limit:
                retry_after = max(1, int(self._window - (now - timestamps[0])) + 1)
                return False, 0, retry_after

            timestamps.append(now)
            remaining = max(0, limit - len(timestamps))
            return True, remaining, 0

    def _evict_expired_if_needed(self, cutoff: float) -> None:
        if len(self._buckets) < self._max_buckets:
            return
        stale_keys = [
            key
            for key, queue in self._buckets.items()
            if not queue or queue[-1] <= cutoff
        ]
        for key in stale_keys:
            self._buckets.pop(key, None)

    def bucket_count(self) -> int:
        with self._lock:
            return len(self._buckets)


def _client_ip(scope, settings: ApiSecuritySettings) -> str:
    """Extract caller IP, trusting right-most X-Forwarded-For hop only when configured."""
    raw_headers = scope.get("headers", [])
    if settings.trust_proxy_headers:
        xff_values = [
            v.decode("latin-1").strip()
            for k, v in raw_headers
            if k.lower() == b"x-forwarded-for" and v.strip()
        ]
        if xff_values:
            hops = [h.strip() for h in xff_values[-1].split(",") if h.strip()]
            if hops:
                return hops[-1]
    client = scope.get("client")
    return client[0] if client else "unknown"


def _client_identifier(scope, settings: ApiSecuritySettings) -> tuple[str, str]:
    """Return (rate_scope, raw_identifier) without trusting X-Forwarded-For unless enabled."""
    method = scope.get("method", "GET").upper()
    path = scope.get("path", "")
    rate_scope = "ingest" if method == "POST" and path.startswith("/api/v1/events/") else "read"
    raw_headers = scope.get("headers", [])

    credential: str | None = None
    try:
        credential = extract_auth_credential(raw_headers)
    except AuthHeaderError:
        # Duplicate, conflicting, malformed, or non-ASCII auth headers are billed
        # to the caller IP bucket and rejected with 401 by the auth dependency.
        credential = None

    if credential and settings.auth_enabled:
        if settings.ingest_api_key and _constant_time_equals(credential, settings.ingest_api_key):
            return rate_scope, "key:ingest"
        if settings.read_api_key and _constant_time_equals(credential, settings.read_api_key):
            return rate_scope, "key:read"

    return rate_scope, f"ip:{_client_ip(scope, settings)}"


class RateLimitMiddleware:
    """Pure ASGI middleware applying the bounded in-process limiter to API routes."""

    def __init__(self, app, *, settings: ApiSecuritySettings, limiter: InProcessRateLimiter) -> None:
        self.app = app
        self.settings = settings
        self.limiter = limiter

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or not self.settings.rate_limit_enabled:
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        is_demo = path.startswith("/api/demo/")
        is_system = path.startswith("/api/system/")
        if path in _HEALTH_PATHS or not (path.startswith("/api/v1/") or is_demo or is_system):
            await self.app(scope, receive, send)
            return

        if is_demo or is_system:
            method = scope.get("method", "GET").upper()
            rate_scope = "demo_ingest" if (is_demo and method == "POST") else "demo_read"
            raw_id = f"ip:{_client_ip(scope, self.settings)}"
            limit = 30 if rate_scope == "demo_ingest" else 120
        else:
            rate_scope, raw_id = _client_identifier(scope, self.settings)
            limit = (
                self.settings.ingest_rate_limit_per_minute
                if rate_scope == "ingest"
                else self.settings.read_rate_limit_per_minute
            )
        bucket_key = self.limiter.fingerprint(rate_scope, raw_id)
        allowed, remaining, retry_after = self.limiter.allow(bucket_key, limit)
        if not allowed:
            await _send_json(
                send,
                429,
                {"detail": {"message": "Rate limit exceeded"}},
                extra_headers=[
                    (b"retry-after", str(retry_after).encode("ascii")),
                    (b"x-ratelimit-limit", str(limit).encode("ascii")),
                    (b"x-ratelimit-remaining", b"0"),
                ],
            )
            return

        async def _send_with_ratelimit(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append((b"x-ratelimit-limit", str(limit).encode("ascii")))
                headers.append((b"x-ratelimit-remaining", str(remaining).encode("ascii")))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, _send_with_ratelimit)


class SecurityHeadersMiddleware:
    """Pure ASGI middleware setting conservative security headers on all HTTP responses."""

    def __init__(self, app, *, production: bool) -> None:
        self.app = app
        self.production = production

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        method = scope.get("method", "").upper()
        is_api = (
            path.startswith("/api/v1/")
            or path.startswith("/api/demo/")
            or path.startswith("/api/system/")
        )
        is_ui = (
            path in {"/", "/dashboard", "/incidents", "/ingest"}
            or path.startswith("/incidents/")
            or path.startswith("/static/")
        )
        is_cacheable_static = (
            method in _SAFE_CACHE_METHODS
            and path.startswith("/static/")
            and posixpath.splitext(path)[1].lower() in _CACHEABLE_STATIC_EXTENSIONS
        )

        async def _send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                status_code = message.get("status", 0)
                headers.append((b"x-content-type-options", b"nosniff"))
                headers.append((b"x-frame-options", b"DENY"))
                headers.append((b"referrer-policy", b"no-referrer"))
                headers.append((b"permissions-policy", b"geolocation=(), microphone=(), camera=()"))
                if is_api:
                    headers.append((b"cache-control", b"no-store"))
                    headers.append((b"content-security-policy", b"default-src 'none'; frame-ancestors 'none'"))
                elif is_ui:
                    headers.append(
                        (
                            b"content-security-policy",
                            b"default-src 'self'; script-src 'self'; style-src 'self'; "
                            b"img-src 'self' data:; connect-src 'self'; font-src 'self'; "
                            b"object-src 'none'; base-uri 'self'; frame-ancestors 'none'",
                        )
                    )
                    if (
                        is_cacheable_static
                        and status_code in {200, 304}
                        and not any(k.lower() == b"cache-control" for k, _ in headers)
                    ):
                        headers.append((b"cache-control", _STATIC_CACHE_CONTROL))
                if self.production:
                    headers.append(
                        (b"strict-transport-security", b"max-age=31536000; includeSubDomains")
                    )
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, _send_with_headers)
