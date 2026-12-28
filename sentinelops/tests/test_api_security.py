"""Comprehensive API security tests (no PostgreSQL required)."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import DataError

from sentinelops.config.settings import ApiSecuritySettings, SecurityConfigurationError
from sentinelops.ingestion.api import create_app
from sentinelops.ingestion.security import InProcessRateLimiter, RequestBodyLimitMiddleware

FIXTURE = Path(__file__).parent / "fixtures" / "cloudwatch_alarm.json"
INGEST_KEY = "ingest-test-key-" + "a" * 32
READ_KEY = "read-test-key-" + "b" * 32


class _FakeSession:
    def execute(self, _stmt):
        return 1

    def get(self, _model, _pk):
        return None

    def scalar(self, _stmt):
        return None

    def scalars(self, _stmt):
        return SimpleNamespace(all=lambda: [])

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _session_factory():
    return _FakeSession()


def _raw_event() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _prod_settings(**overrides) -> ApiSecuritySettings:
    defaults = {
        "SENTINELOPS_ENV": "production",
        "SENTINELOPS_INGEST_API_KEY": INGEST_KEY,
        "SENTINELOPS_READ_API_KEY": READ_KEY,
        "SENTINELOPS_INGEST_RATE_LIMIT_PER_MINUTE": "5",
        "SENTINELOPS_READ_RATE_LIMIT_PER_MINUTE": "5",
    }
    defaults.update(overrides)
    return ApiSecuritySettings.from_env(defaults)


def test_create_app_fails_closed_when_security_settings_omitted():
    with pytest.raises(SecurityConfigurationError, match="security_settings is required"):
        create_app(_session_factory)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad_overrides",
    [
        {"SENTINELOPS_AUTH_ENABLED": "false"},
        {"SENTINELOPS_INGEST_API_KEY": ""},
        {"SENTINELOPS_READ_API_KEY": ""},
        {"SENTINELOPS_INGEST_API_KEY": "short-key"},
        {"SENTINELOPS_READ_API_KEY": "short-key"},
        {"SENTINELOPS_READ_API_KEY": INGEST_KEY},
        {"SENTINELOPS_ALLOWED_ORIGINS": "*"},
        {"SENTINELOPS_ENV": "staging"},
        {"SENTINELOPS_AUTH_ENABLED": "maybe"},
    ],
)
def test_production_config_fails_fast_and_never_leaks_secrets(bad_overrides):
    env = {
        "SENTINELOPS_ENV": "production",
        "SENTINELOPS_INGEST_API_KEY": INGEST_KEY,
        "SENTINELOPS_READ_API_KEY": READ_KEY,
    }
    env.update(bad_overrides)
    with pytest.raises(SecurityConfigurationError) as exc_info:
        ApiSecuritySettings.from_env(env)
    msg = str(exc_info.value)
    assert INGEST_KEY not in msg
    assert READ_KEY not in msg


def test_all_api_v1_routes_require_scoped_auth_and_health_stays_public():
    settings = _prod_settings(
        SENTINELOPS_INGEST_RATE_LIMIT_PER_MINUTE="50",
        SENTINELOPS_READ_RATE_LIMIT_PER_MINUTE="50",
    )
    client = TestClient(create_app(_session_factory, security_settings=settings))
    inc_id = uuid4()

    # Health endpoints remain public in production.
    for path in ("/health/live", "/health/ready", "/health"):
        assert client.get(path).status_code == 200

    # Missing auth -> 401 on every /api/v1/* route.
    assert client.post("/api/v1/events/cloudwatch", json=_raw_event()).status_code == 401
    for path in (
        "/api/v1/incidents",
        "/api/v1/dashboard/summary",
        f"/api/v1/incidents/{inc_id}",
        f"/api/v1/incidents/{inc_id}/evidence",
        f"/api/v1/incidents/{inc_id}/investigations",
        f"/api/v1/incidents/{inc_id}/investigation",
        f"/api/v1/investigations/{inc_id}",
    ):
        resp = client.get(path)
        assert resp.status_code == 401, path
        assert "www-authenticate" in resp.headers

    # Wrong key -> 401.
    assert (
        client.get(
            f"/api/v1/incidents/{inc_id}",
            headers={"X-API-Key": "wrong-key"},
        ).status_code
        == 401
    )

    # Query param key must never be accepted.
    assert (
        client.get(f"/api/v1/incidents/{inc_id}?api_key={READ_KEY}").status_code == 401
    )

    # Scope separation: ingest key cannot read; read key cannot ingest -> 403.
    assert (
        client.get(
            f"/api/v1/incidents/{inc_id}",
            headers={"X-API-Key": INGEST_KEY},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/events/cloudwatch",
            json=_raw_event(),
            headers={"X-API-Key": READ_KEY},
        ).status_code
        == 403
    )

    # Conflicting headers -> 401.
    assert (
        client.get(
            f"/api/v1/incidents/{inc_id}",
            headers={"X-API-Key": READ_KEY, "Authorization": f"Bearer {INGEST_KEY}"},
        ).status_code
        == 401
    )

    # Malformed Authorization header -> 401.
    assert (
        client.get(
            f"/api/v1/incidents/{inc_id}",
            headers={"Authorization": "Basic abc"},
        ).status_code
        == 401
    )

    # Valid read key via X-API-Key and Bearer passes auth (404 from empty fake repo).
    assert (
        client.get(
            f"/api/v1/incidents/{inc_id}",
            headers={"X-API-Key": READ_KEY},
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/api/v1/incidents/{inc_id}",
            headers={"Authorization": f"Bearer {READ_KEY}"},
        ).status_code
        == 404
    )


def test_ingest_auth_accepts_valid_key_and_persists_through_repo(monkeypatch):
    import sentinelops.ingestion.api as api_mod

    fake_id = uuid4()

    class _OkRepo:
        def create_from_event(self, _session, _request):
            return SimpleNamespace(incident_id=fake_id, duplicate=False)

    monkeypatch.setattr(api_mod, "IncidentRepository", _OkRepo)
    client = TestClient(create_app(_session_factory, security_settings=_prod_settings()))

    resp = client.post(
        "/api/v1/events/cloudwatch",
        json=_raw_event(),
        headers={"X-API-Key": INGEST_KEY},
    )
    assert resp.status_code == 200
    assert resp.json()["incident_id"] == str(fake_id)

    resp_bearer = client.post(
        "/api/v1/events/cloudwatch",
        json=_raw_event(),
        headers={"Authorization": f"Bearer {INGEST_KEY}"},
    )
    assert resp_bearer.status_code == 200


def test_docs_routes_disabled_in_production_and_enabled_in_test():
    prod_client = TestClient(create_app(_session_factory, security_settings=_prod_settings()))
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert prod_client.get(path).status_code == 404

    test_client = TestClient(
        create_app(_session_factory, security_settings=ApiSecuritySettings.for_testing())
    )
    assert test_client.get("/docs").status_code == 200
    assert test_client.get("/openapi.json").status_code == 200


def test_security_headers_and_cors_behavior():
    prod_client = TestClient(create_app(_session_factory, security_settings=_prod_settings()))
    api_resp = prod_client.get(f"/api/v1/incidents/{uuid4()}", headers={"X-API-Key": READ_KEY})
    assert api_resp.headers["x-content-type-options"] == "nosniff"
    assert api_resp.headers["x-frame-options"] == "DENY"
    assert api_resp.headers["referrer-policy"] == "no-referrer"
    assert api_resp.headers["cache-control"] == "no-store"
    assert "default-src 'none'" in api_resp.headers["content-security-policy"]
    assert "max-age=31536000" in api_resp.headers["strict-transport-security"]
    assert "access-control-allow-origin" not in api_resp.headers

    cors_settings = ApiSecuritySettings.for_testing(allowed_origins=("https://console.example.com",))
    cors_client = TestClient(create_app(_session_factory, security_settings=cors_settings))
    allowed = cors_client.get(
        f"/api/v1/incidents/{uuid4()}",
        headers={"Origin": "https://console.example.com"},
    )
    assert allowed.headers["access-control-allow-origin"] == "https://console.example.com"
    assert "access-control-allow-credentials" not in allowed.headers
    assert "strict-transport-security" not in allowed.headers

    denied = cors_client.get(
        f"/api/v1/incidents/{uuid4()}",
        headers={"Origin": "https://evil.example.com"},
    )
    assert "access-control-allow-origin" not in denied.headers


def test_rate_limiter_fingerprint_eviction_and_window_reset():
    now = [100.0]
    limiter = InProcessRateLimiter(window_seconds=60.0, max_buckets=3, clock=lambda: now[0])

    fp = limiter.fingerprint("read", READ_KEY)
    assert READ_KEY not in fp
    assert len(fp) == 32

    assert limiter.allow(fp, 2) == (True, 1, 0)
    assert limiter.allow(fp, 2) == (True, 0, 0)
    allowed, remaining, retry_after = limiter.allow(fp, 2)
    assert allowed is False and remaining == 0 and retry_after >= 1

    # Advance past window -> resets.
    now[0] += 61.0
    assert limiter.allow(fp, 2) == (True, 1, 0)

    # Bounded bucket count never exceeds max_buckets.
    for i in range(10):
        limiter.allow(limiter.fingerprint("read", f"ip:{i}"), 5)
    assert limiter.bucket_count() == 3


def test_rate_limit_middleware_exempts_health_and_blocks_spoofed_keys():
    now = [0.0]
    limiter = InProcessRateLimiter(window_seconds=60.0, clock=lambda: now[0])
    settings = _prod_settings(SENTINELOPS_READ_RATE_LIMIT_PER_MINUTE="2")
    client = TestClient(
        create_app(_session_factory, security_settings=settings, rate_limiter=limiter)
    )
    inc_id = uuid4()

    # Health checks are never rate-limited.
    for _ in range(5):
        assert client.get("/health/live").status_code == 200

    # Spoofed invalid keys share client IP bucket and still hit 429.
    assert client.get(f"/api/v1/incidents/{inc_id}", headers={"X-API-Key": "fake-1"}).status_code == 401
    assert client.get(f"/api/v1/incidents/{inc_id}", headers={"X-API-Key": "fake-2"}).status_code == 401
    throttled = client.get(f"/api/v1/incidents/{inc_id}", headers={"X-API-Key": "fake-3"})
    assert throttled.status_code == 429
    assert int(throttled.headers["retry-after"]) >= 1
    assert throttled.headers["x-ratelimit-remaining"] == "0"


def test_request_body_limit_middleware_streaming_exact_and_over():
    async def _run_asgi(headers: list[tuple[bytes, bytes]], chunks: list[bytes], max_bytes: int):
        sent_messages: list[dict] = []
        received_body: list[bytes] = []

        async def inner_app(scope, receive, send):
            more = True
            while more:
                msg = await receive()
                received_body.append(msg.get("body", b""))
                more = bool(msg.get("more_body", False))
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        idx = 0

        async def receive():
            nonlocal idx
            chunk = chunks[idx]
            idx += 1
            return {"type": "http.request", "body": chunk, "more_body": idx < len(chunks)}

        async def send(msg):
            sent_messages.append(msg)

        middleware = RequestBodyLimitMiddleware(inner_app, max_bytes=max_bytes)
        scope = {"type": "http", "method": "POST", "path": "/api/v1/events/cloudwatch", "headers": headers}
        await middleware(scope, receive, send)
        return sent_messages[0]["status"], b"".join(received_body)

    # Exact limit across multiple chunks (no Content-Length) -> 200 and full body preserved.
    status, body = asyncio.run(_run_asgi([], [b"1234", b"5678", b"90"], max_bytes=10))
    assert status == 200 and body == b"1234567890"

    # One byte over limit across multiple chunks (no Content-Length) -> 413 without calling inner app.
    status, body = asyncio.run(_run_asgi([], [b"1234", b"5678", b"901"], max_bytes=10))
    assert status == 413 and body == b""

    # Declared oversized Content-Length -> 413 immediately.
    status, body = asyncio.run(_run_asgi([(b"content-length", b"11")], [b"1"], max_bytes=10))
    assert status == 413 and body == b""

    # Invalid / negative / non-strict ASCII / conflicting Content-Length -> 400.
    for bad_headers in (
        [(b"content-length", b"abc")],
        [(b"content-length", b"-5")],
        [(b"content-length", b"+5")],
        [(b"content-length", b"1_000")],
        [(b"content-length", b"")],
        [(b"content-length", b"5"), (b"content-length", b"6")],
    ):
        status, body = asyncio.run(_run_asgi(bad_headers, [b"1"], max_bytes=10))
        assert status == 400 and body == b""


def test_input_validation_bounds_and_data_error_return_422(monkeypatch):
    client = TestClient(
        create_app(_session_factory, security_settings=ApiSecuritySettings.for_testing())
    )

    # Oversized alarmName -> 422.
    ev = _raw_event()
    ev["detail"]["alarmName"] = "a" * 257
    assert client.post("/api/v1/events/cloudwatch", json=ev).status_code == 422

    # Oversized resource identifier -> 422.
    ev = _raw_event()
    ev["resources"] = ["r" * 1025]
    assert client.post("/api/v1/events/cloudwatch", json=ev).status_code == 422

    # Too many resources -> 422.
    ev = _raw_event()
    ev["resources"] = [f"arn:aws:cloudwatch:us-east-1:123456789012:alarm:a{i}" for i in range(21)]
    assert client.post("/api/v1/events/cloudwatch", json=ev).status_code == 422

    # Oversized state.reason -> 422.
    ev = _raw_event()
    ev["detail"]["state"]["reason"] = "x" * 4097
    assert client.post("/api/v1/events/cloudwatch", json=ev).status_code == 422

    # Deeply nested detail -> 422.
    ev = _raw_event()
    nested: dict = {"leaf": "ok"}
    for _ in range(10):
        nested = {"n": nested}
    ev["detail"]["extra_nested"] = nested
    assert client.post("/api/v1/events/cloudwatch", json=ev).status_code == 422

    # Oversized version -> 422.
    ev = _raw_event()
    ev["version"] = "9" * 33
    assert client.post("/api/v1/events/cloudwatch", json=ev).status_code == 422

    # Valid EventBridge extra metadata remains compatible.
    import sentinelops.ingestion.api as api_mod

    class _OkRepo:
        def create_from_event(self, _session, _request):
            return SimpleNamespace(incident_id=uuid4(), duplicate=False)

    monkeypatch.setattr(api_mod, "IncidentRepository", _OkRepo)
    ok_client = TestClient(
        create_app(_session_factory, security_settings=ApiSecuritySettings.for_testing())
    )
    ev = _raw_event()
    ev["replay-name"] = "my-replay"
    assert ok_client.post("/api/v1/events/cloudwatch", json=ev).status_code == 200

    # DataError from PostgreSQL maps to 422 instead of 503.
    class _DataErrorRepo:
        def create_from_event(self, _session, _request):
            raise DataError("INSERT ...", {}, Exception("value too long"))

    monkeypatch.setattr(api_mod, "IncidentRepository", _DataErrorRepo)
    data_err_client = TestClient(
        create_app(_session_factory, security_settings=ApiSecuritySettings.for_testing())
    )
    assert data_err_client.post("/api/v1/events/cloudwatch", json=_raw_event()).status_code == 422


async def _call_asgi(
    app,
    method: str,
    path: str,
    headers: list[tuple[bytes, bytes]],
    body: bytes = b"",
    client: tuple[str, int] = ("198.51.100.10", 12345),
) -> tuple[int, dict[str, str], bytes]:
    sent: list[dict] = []
    body_sent = False

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(msg):
        sent.append(msg)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": headers,
        "client": client,
        "server": ("testserver", 443),
    }
    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    resp_headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in start.get("headers", [])}
    resp_body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], resp_headers, resp_body


def _assert_api_security_headers(headers: dict[str, str], *, expect_hsts: bool = True) -> None:
    assert headers.get("x-content-type-options") == "nosniff"
    assert headers.get("x-frame-options") == "DENY"
    assert headers.get("referrer-policy") == "no-referrer"
    assert "geolocation=()" in headers.get("permissions-policy", "")
    assert headers.get("cache-control") == "no-store"
    assert "default-src 'none'" in headers.get("content-security-policy", "")
    if expect_hsts:
        assert "max-age=31536000" in headers.get("strict-transport-security", "")


def test_duplicate_and_non_ascii_auth_headers_return_401_never_500():
    now = [0.0]
    limiter = InProcessRateLimiter(window_seconds=60.0, clock=lambda: now[0])
    settings = _prod_settings(
        SENTINELOPS_READ_RATE_LIMIT_PER_MINUTE="50",
        SENTINELOPS_INGEST_RATE_LIMIT_PER_MINUTE="50",
    )
    app = create_app(_session_factory, security_settings=settings, rate_limiter=limiter)
    path = f"/api/v1/incidents/{uuid4()}"

    cases = [
        # Duplicate X-API-Key (identical, valid+invalid, invalid+valid).
        [(b"x-api-key", READ_KEY.encode("ascii")), (b"x-api-key", READ_KEY.encode("ascii"))],
        [(b"x-api-key", READ_KEY.encode("ascii")), (b"x-api-key", b"invalid-dup")],
        [(b"x-api-key", b"invalid-dup"), (b"x-api-key", READ_KEY.encode("ascii"))],
        # Duplicate Authorization (identical, valid+invalid, invalid+valid).
        [
            (b"authorization", f"Bearer {READ_KEY}".encode("ascii")),
            (b"authorization", f"Bearer {READ_KEY}".encode("ascii")),
        ],
        [
            (b"authorization", f"Bearer {READ_KEY}".encode("ascii")),
            (b"authorization", b"Bearer invalid-dup"),
        ],
        [
            (b"authorization", b"Bearer invalid-dup"),
            (b"authorization", f"Bearer {READ_KEY}".encode("ascii")),
        ],
        # Non-ASCII X-API-Key and Authorization: Bearer values.
        [(b"x-api-key", b"caf\xe9-secret")],
        [(b"x-api-key", b"\xff\xfe")],
        [(b"authorization", b"Bearer caf\xe9-secret")],
        [(b"authorization", b"Bearer \xe9")],
    ]

    for headers in cases:
        status, resp_headers, body = asyncio.run(_call_asgi(app, "GET", path, headers))
        assert status == 401, f"expected 401 for {headers!r}, got {status}"
        assert "www-authenticate" in resp_headers
        _assert_api_security_headers(resp_headers, expect_hsts=True)
        decoded = body.decode("utf-8", errors="ignore")
        assert READ_KEY not in decoded
        assert INGEST_KEY not in decoded

    # Legitimate single-header read key still works and has not exhausted a separate key bucket.
    status, resp_headers, _ = asyncio.run(
        _call_asgi(app, "GET", path, [(b"x-api-key", READ_KEY.encode("ascii"))])
    )
    assert status == 404
    assert resp_headers["x-ratelimit-remaining"] == "49"

    # Valid key sent with duplicate invalid header cannot bypass per-key rate limit.
    strict_limiter = InProcessRateLimiter(window_seconds=60.0, clock=lambda: now[0])
    strict_settings = _prod_settings(SENTINELOPS_READ_RATE_LIMIT_PER_MINUTE="2")
    strict_app = create_app(
        _session_factory, security_settings=strict_settings, rate_limiter=strict_limiter
    )
    dup_headers = [(b"x-api-key", READ_KEY.encode("ascii")), (b"x-api-key", b"dummy")]
    assert asyncio.run(_call_asgi(strict_app, "GET", path, dup_headers))[0] == 401
    assert asyncio.run(_call_asgi(strict_app, "GET", path, dup_headers))[0] == 401
    throttled_status, throttled_headers, _ = asyncio.run(
        _call_asgi(strict_app, "GET", path, dup_headers)
    )
    assert throttled_status == 429
    _assert_api_security_headers(throttled_headers, expect_hsts=True)


def test_security_headers_and_cors_on_all_status_codes_including_400_and_413():
    now = [0.0]
    limiter = InProcessRateLimiter(window_seconds=60.0, clock=lambda: now[0])
    settings = _prod_settings(
        SENTINELOPS_INGEST_RATE_LIMIT_PER_MINUTE="3",
        SENTINELOPS_READ_RATE_LIMIT_PER_MINUTE="2",
        SENTINELOPS_MAX_REQUEST_BYTES="2048",
        SENTINELOPS_ALLOWED_ORIGINS="https://console.example.com",
    )
    app = create_app(_session_factory, security_settings=settings, rate_limiter=limiter)
    origin = (b"origin", b"https://console.example.com")
    read_auth = (b"x-api-key", READ_KEY.encode("ascii"))
    ingest_auth = (b"x-api-key", INGEST_KEY.encode("ascii"))
    inc_path = f"/api/v1/incidents/{uuid4()}"
    ingest_path = "/api/v1/events/cloudwatch"

    # Normal API response (404 for unknown incident).
    status, headers, _ = asyncio.run(_call_asgi(app, "GET", inc_path, [read_auth, origin]))
    assert status == 404
    _assert_api_security_headers(headers, expect_hsts=True)
    assert headers.get("access-control-allow-origin") == "https://console.example.com"

    # 401 response.
    status, headers, _ = asyncio.run(_call_asgi(app, "GET", inc_path, [origin]))
    assert status == 401
    _assert_api_security_headers(headers, expect_hsts=True)
    assert headers.get("access-control-allow-origin") == "https://console.example.com"

    # 429 response (third unauthenticated request from same IP exceeds limit=2).
    assert asyncio.run(_call_asgi(app, "GET", inc_path, [origin]))[0] == 401
    status, headers, _ = asyncio.run(_call_asgi(app, "GET", inc_path, [origin]))
    assert status == 429
    _assert_api_security_headers(headers, expect_hsts=True)
    assert headers.get("access-control-allow-origin") == "https://console.example.com"

    # 400 response from RequestBodyLimitMiddleware (non-strict Content-Length).
    status, headers, _ = asyncio.run(
        _call_asgi(
            app,
            "POST",
            ingest_path,
            [ingest_auth, origin, (b"content-length", b"1_000")],
            body=b"{}",
        )
    )
    assert status == 400
    _assert_api_security_headers(headers, expect_hsts=True)
    assert headers.get("access-control-allow-origin") == "https://console.example.com"

    # 413 response from RequestBodyLimitMiddleware (oversized body).
    status, headers, _ = asyncio.run(
        _call_asgi(
            app,
            "POST",
            ingest_path,
            [ingest_auth, origin, (b"content-length", b"5000")],
            body=b"x" * 10,
        )
    )
    assert status == 413
    _assert_api_security_headers(headers, expect_hsts=True)
    assert headers.get("access-control-allow-origin") == "https://console.example.com"


def test_api_security_settings_repr_hides_keys():
    settings = _prod_settings()
    rendered = repr(settings)
    assert INGEST_KEY not in rendered
    assert READ_KEY not in rendered
