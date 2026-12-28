"""Tests for single-URL web UI, isolated Demo API, capabilities, and list/summary APIs."""

import json
import os
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from sentinelops.config.settings import ApiSecuritySettings
from sentinelops.database.models import Base, Incident
from sentinelops.ingestion.api import create_app
from sentinelops.queue.dispatcher import OutboxDispatcher
from sentinelops.queue.postgres import PostgresQueue
from sentinelops.web.demo import IsolatedDemoStore
from sentinelops.worker import EventWorker

FIXTURE = Path(__file__).parent / "fixtures" / "cloudwatch_alarm.json"
INGEST_KEY = "ingest-ui-test-key-" + "a" * 32
READ_KEY = "read-ui-test-key-" + "b" * 32
TEST_URL = os.getenv("SENTINELOPS_TEST_DATABASE_URL", "")


def _prod_settings() -> ApiSecuritySettings:
    return ApiSecuritySettings.from_env(
        {
            "SENTINELOPS_ENV": "production",
            "SENTINELOPS_INGEST_API_KEY": INGEST_KEY,
            "SENTINELOPS_READ_API_KEY": READ_KEY,
            "SENTINELOPS_INGEST_RATE_LIMIT_PER_MINUTE": "50",
            "SENTINELOPS_READ_RATE_LIMIT_PER_MINUTE": "50",
        }
    )


def _fail_session_factory():
    """Guarantees demo and UI routes never touch PostgreSQL."""
    raise AssertionError("Database session must not be opened for UI or Demo routes")


def _raw_event(event_id: str = "ui-test-event-001", alarm_name: str = "payments-5xx") -> dict:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    data["id"] = event_id
    data["detail"]["alarmName"] = alarm_name
    return data


def test_single_url_ui_pages_serve_html_with_strict_csp_and_no_inline_scripts():
    client = TestClient(create_app(_fail_session_factory, security_settings=_prod_settings()))
    for path in ("/", "/dashboard", "/incidents", "/incidents/11111111-demo-4000-8000-000000000001", "/ingest"):
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert "text/html" in resp.headers["content-type"]
        csp = resp.headers["content-security-policy"]
        assert "default-src 'self'" in csp
        assert "script-src 'self'" in csp
        assert "unsafe-inline" not in csp
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["x-frame-options"] == "DENY"
        assert "max-age=31536000" in resp.headers["strict-transport-security"]
        assert INGEST_KEY not in resp.text
        assert READ_KEY not in resp.text
        # Every script tag must load from /static/ (zero inline script execution).
        assert "<script>" not in resp.text

    for asset in (
        "/static/styles.css",
        "/static/common.js",
        "/static/landing.js",
        "/static/dashboard.js",
        "/static/incidents.js",
        "/static/incident_detail.js",
        "/static/ingest.js",
        "/static/architecture.svg",
        "/static/favicon.svg",
    ):
        resp = client.get(asset)
        assert resp.status_code == 200, asset
        assert INGEST_KEY not in resp.text
        assert READ_KEY not in resp.text


def test_system_capabilities_endpoint_is_public_and_secret_free():
    client = TestClient(create_app(_fail_session_factory, security_settings=_prod_settings()))
    resp = client.get("/api/system/capabilities")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    assert "default-src 'none'" in resp.headers["content-security-policy"]
    body = resp.json()
    assert body["demo_mode_enabled"] is True
    assert body["auth_enabled"] is True
    assert body["investigation_is_real_llm"] is False
    assert body["embedded_worker_enabled"] is False
    assert INGEST_KEY not in resp.text
    assert READ_KEY not in resp.text


def test_demo_api_works_without_keys_never_touches_db_and_supports_idempotency():
    client = TestClient(create_app(_fail_session_factory, security_settings=_prod_settings()))

    summary = client.get("/api/demo/summary")
    assert summary.status_code == 200
    assert summary.headers["cache-control"] == "no-store"
    assert "default-src 'none'" in summary.headers["content-security-policy"]
    sdata = summary.json()
    assert sdata["is_demo"] is True
    assert sdata["total_incidents"] == 5

    listed = client.get("/api/demo/incidents?q=payments&severity=critical")
    assert listed.status_code == 200
    ldata = listed.json()
    assert ldata["total"] == 1
    first_id = ldata["items"][0]["id"]

    detail = client.get(f"/api/demo/incidents/{first_id}")
    assert detail.status_code == 200
    assert detail.json()["is_demo"] is True
    assert detail.json()["processing_status"] == "processed"

    evidence = client.get(f"/api/demo/incidents/{first_id}/evidence")
    assert evidence.status_code == 200
    assert evidence.json()["count"] == 3
    assert evidence.json()["items"][0]["payload"]["simulated"] is True

    inv = client.get(f"/api/demo/incidents/{first_id}/investigation")
    assert inv.status_code == 200
    assert inv.json()["run"]["provider_id"] == "fake"
    assert inv.json()["run"]["simulated"] is True

    assert client.get("/api/demo/incidents/nonexistent").status_code == 404

    # Invalid event rejected with 422 using the real CloudWatch normalizer.
    assert client.post("/api/demo/events/cloudwatch", json={"source": "aws.cloudwatch"}).status_code == 422

    # Valid event accepted, retry returns duplicate with identical incident_id.
    ev = _raw_event("demo-live-001", "demo-search-alarm")
    r1 = client.post("/api/demo/events/cloudwatch", json=ev)
    r2 = client.post("/api/demo/events/cloudwatch", json=ev)
    assert r1.status_code == r2.status_code == 200
    assert r1.json()["status"] == "accepted"
    assert r2.json()["status"] == "duplicate"
    assert r1.json()["incident_id"] == r2.json()["incident_id"]
    assert r1.json()["is_demo"] is True


def test_demo_store_bounds_submitted_entries_and_preserves_seeds():
    store = IsolatedDemoStore(max_submitted=3)
    for i in range(6):
        res = store.ingest_event(_raw_event(f"bounded-ev-{i}", f"alarm-{i}"))
        assert res["status"] == "accepted"
    items, total = store.list_incidents(limit=20)
    assert total == 8  # 5 seeds + 3 newest submitted
    assert len(items) == 8
    assert store.get_entry("11111111-demo-4000-8000-000000000001") is not None


def test_new_v1_list_and_summary_routes_require_read_auth():
    client = TestClient(create_app(_fail_session_factory, security_settings=_prod_settings()))
    for path in ("/api/v1/incidents", "/api/v1/dashboard/summary"):
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"X-API-Key": INGEST_KEY}).status_code == 403


def test_frontend_templates_are_accessible_csp_safe_and_show_demo_data_label():
    client = TestClient(create_app(_fail_session_factory, security_settings=_prod_settings()))

    # Landing page has skip link, live capabilities table, and honest scope notice.
    landing = client.get("/").text
    assert 'class="skip-link"' in landing
    assert 'id="capabilities-body"' in landing
    assert 'id="hero-status-text"' in landing
    assert "Demo Mode" in landing and "no live LLM" in landing

    # All console pages have sidebar shell, persistent DEMO DATA badge, skip link, and modal.
    for path in ("/dashboard", "/incidents", "/incidents/11111111-demo-4000-8000-000000000001", "/ingest"):
        html = client.get(path).text
        assert 'class="skip-link"' in html, path
        assert 'id="app-sidebar"' in html, path
        assert 'id="mobile-menu-btn"' in html, path
        assert 'id="mode-badge"' in html, path
        assert "DEMO DATA" in html, path
        assert "never modify production PostgreSQL" in html or "never queries or writes production PostgreSQL" in html or "never write to production PostgreSQL" in html, path
        assert 'id="operator-modal"' in html, path
        # Strict CSP hygiene: no inline event handlers or inline style attributes.
        assert "onclick=" not in html.lower(), path
        assert "onchange=" not in html.lower(), path
        assert ' style="' not in html.lower(), path
        assert "<script>" not in html.lower(), path

    # Dashboard exposes all real aggregate metric containers.
    dash_html = client.get("/dashboard").text
    for elem_id in (
        "kpi-total",
        "kpi-critical",
        "kpi-pending",
        "kpi-evidence",
        "kpi-ev-runs",
        "kpi-ev-items",
        "kpi-inv-runs",
        "kpi-inv-reports",
        "sev-bars",
        "status-bars",
        "event-bars",
        "outbox-bars",
        "queue-bars",
        "ev-status-bars",
        "inv-status-bars",
        "sys-health",
        "sys-caps",
        "sys-worker-note",
    ):
        assert f'id="{elem_id}"' in dash_html, elem_id

    # Incidents page exposes real API filter & sort controls.
    inc_html = client.get("/incidents").text
    for elem_id in ("filter-q", "filter-severity", "filter-status", "sort-by", "sort-order", "prev-btn", "next-btn"):
        assert f'id="{elem_id}"' in inc_html, elem_id

    # Ingest page explains the 4-step workflow and keeps demo safe target clear.
    ingest_html = client.get("/ingest").text
    assert 'class="workflow-strip"' in ingest_html
    assert 'id="ingest-target"' in ingest_html
    assert 'id="ingest-result"' in ingest_html


def test_frontend_js_modules_are_safe_storage_free_and_strict_about_modes():
    static_dir = Path(__file__).resolve().parent.parent / "web" / "static"
    js_files = sorted(static_dir.glob("*.js"))
    assert len(js_files) >= 6

    forbidden_patterns = (
        "innerHTML",
        "outerHTML",
        "document.write",
        "eval(",
        "new Function",
        "localStorage",
        "sessionStorage",
        "document.cookie",
        INGEST_KEY,
        READ_KEY,
    )
    for path in js_files:
        src = path.read_text(encoding="utf-8")
        code_only = "\n".join(line for line in src.splitlines() if not line.lstrip().startswith("//"))
        for pat in forbidden_patterns:
            assert pat not in code_only, f"forbidden pattern {pat!r} found in {path.name}"

    common_js = (static_dir / "common.js").read_text(encoding="utf-8")
    assert "Network error" in common_js
    assert "try {" in common_js and "catch {" in common_js
    assert "Escape" in common_js
    assert "aria-current" in common_js

    # Incident detail must NEVER silently switch from Operator Mode to Demo Mode on -demo- IDs.
    detail_js = (static_dir / "incident_detail.js").read_text(encoding="utf-8")
    assert 'id.includes("-demo-")' not in detail_js or "const inDemoMode = !isOperatorMode();" in detail_js
    assert "const inDemoMode = !isOperatorMode();" in detail_js
    assert "proc.investigation_status" in detail_js
    assert "proc.evidence_collection_available" in detail_js
    assert "proc.investigation_available" in detail_js
    assert "Failed to load evidence" in detail_js
    assert "Failed to load investigation" in detail_js

    # Dashboard uses new Phase A/B summary & capability fields and resets on error.
    dashboard_js = (static_dir / "dashboard.js").read_text(encoding="utf-8")
    for field in (
        "events_by_processing_status",
        "outbox_by_status",
        "queue_by_state",
        "evidence_runs_by_status",
        "evidence_items_total",
        "investigation_runs_by_status",
        "investigation_reports_total",
        "evidence_collection_enabled",
        "investigation_enabled",
        "background_processing_enabled",
        "worker_note",
        "resetMetrics()",
    ):
        assert field in dashboard_js, field

    # Incidents page uses real API sorting & has_more metadata.
    incidents_js = (static_dir / "incidents.js").read_text(encoding="utf-8")
    for field in ("sort_by", "sort_order", "has_more", "/api/demo/incidents", "/api/v1/incidents"):
        assert field in incidents_js, field

    # Landing page uses new capabilities flags and handles failure state.
    landing_js = (static_dir / "landing.js").read_text(encoding="utf-8")
    for field in (
        "incident_management_enabled",
        "event_ingestion_enabled",
        "evidence_collection_enabled",
        "investigation_enabled",
        "background_processing_enabled",
        "Unable to load runtime capabilities",
    ):
        assert field in landing_js, field

    # Ingest page handles network errors and checks ingest key presence in Operator Mode.
    ingest_js = (static_dir / "ingest.js").read_text(encoding="utf-8")
    assert "/api/demo/events/cloudwatch" in ingest_js
    assert "/api/v1/events/cloudwatch" in ingest_js
    assert "hasIngestKey" in ingest_js
    assert "data_label" in ingest_js


def test_static_asset_caching_headers_and_isolation():
    expected_cc = "public, max-age=300, stale-while-revalidate=3600"
    client = TestClient(create_app(_fail_session_factory, security_settings=_prod_settings()))

    # 1-3, 6-8: Eligible static CSS, JS, and SVG assets get safe caching, CSP, security headers, and MIME types.
    static_expectations = [
        ("/static/styles.css", "text/css"),
        ("/static/common.js", "javascript"),
        ("/static/landing.js", "javascript"),
        ("/static/dashboard.js", "javascript"),
        ("/static/incidents.js", "javascript"),
        ("/static/incident_detail.js", "javascript"),
        ("/static/ingest.js", "javascript"),
        ("/static/architecture.svg", "image/svg+xml"),
        ("/static/favicon.svg", "image/svg+xml"),
    ]
    for path, expected_ct in static_expectations:
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert expected_ct in resp.headers["content-type"], (path, resp.headers["content-type"])
        assert resp.headers.get("cache-control") == expected_cc, path
        assert "immutable" not in resp.headers.get("cache-control", "")
        assert "etag" in resp.headers, path
        csp = resp.headers["content-security-policy"]
        assert "default-src 'self'" in csp
        assert "script-src 'self'" in csp
        assert "unsafe-inline" not in csp
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["x-frame-options"] == "DENY"
        assert resp.headers["referrer-policy"] == "no-referrer"
        assert resp.headers["permissions-policy"] == "geolocation=(), microphone=(), camera=()"
        assert "max-age=31536000" in resp.headers["strict-transport-security"]

        # HEAD and conditional 304 responses preserve the caching policy.
        head_resp = client.head(path)
        assert head_resp.status_code == 200, path
        assert head_resp.headers.get("cache-control") == expected_cc, path

        not_modified = client.get(path, headers={"If-None-Match": resp.headers["etag"]})
        assert not_modified.status_code == 304, path
        assert not_modified.headers.get("cache-control") == expected_cc, path

    # 9: Missing static assets return 404 and are NOT publicly cached.
    for missing in ("/static/does-not-exist.js", "/static/missing.css", "/static/missing.svg"):
        resp = client.get(missing)
        assert resp.status_code == 404, missing
        assert "cache-control" not in resp.headers, missing

    # HTML pages must NOT inherit the static asset Cache-Control header.
    for page in ("/", "/dashboard", "/incidents", "/incidents/11111111-demo-4000-8000-000000000001", "/ingest"):
        resp = client.get(page)
        assert resp.status_code == 200, page
        assert "cache-control" not in resp.headers, page

    # 4-5: API endpoints strictly preserve no-store and default-src 'none'.
    for api_path in ("/api/system/capabilities", "/api/demo/summary", "/api/demo/incidents"):
        resp = client.get(api_path)
        assert resp.status_code == 200, api_path
        assert resp.headers["cache-control"] == "no-store", api_path
        assert "default-src 'none'" in resp.headers["content-security-policy"], api_path

    # Unauthenticated protected API retains no-store and 401.
    unauth = client.get("/api/v1/incidents")
    assert unauth.status_code == 401
    assert unauth.headers["cache-control"] == "no-store"
    assert "default-src 'none'" in unauth.headers["content-security-policy"]


@pytest.mark.skipif(
    not TEST_URL.startswith("postgresql+psycopg://"),
    reason="dedicated PostgreSQL test database not configured",
)
def test_postgres_list_summary_processing_state_and_demo_isolation():
    engine = create_engine(TEST_URL, pool_pre_ping=True)
    if "test" not in (engine.url.database or "").lower():
        pytest.fail("SENTINELOPS_TEST_DATABASE_URL database name must contain 'test'")
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    try:
        client = TestClient(create_app(sessions, security_settings=_prod_settings()))
        ingest_headers = {"X-API-Key": INGEST_KEY}
        read_headers = {"X-API-Key": READ_KEY}

        # Demo submission must never write to PostgreSQL.
        demo_resp = client.post("/api/demo/events/cloudwatch", json=_raw_event("demo-only-999"))
        assert demo_resp.status_code == 200
        with sessions() as s:
            assert s.scalar(select(func.count(Incident.id))) == 0

        # Ingest two real events.
        ev1 = _raw_event("real-ev-1", "checkout-5xx-spike")
        ev2 = _raw_event("real-ev-2", "auth-recovery-100%")
        ev2["detail"]["state"]["value"] = "OK"
        id1 = client.post("/api/v1/events/cloudwatch", json=ev1, headers=ingest_headers).json()["incident_id"]
        id2 = client.post("/api/v1/events/cloudwatch", json=ev2, headers=ingest_headers).json()["incident_id"]

        # Detail includes processing/outbox state before dispatcher runs.
        d1 = client.get(f"/api/v1/incidents/{id1}", headers=read_headers).json()
        assert d1["processing_status"] == "accepted"
        assert d1["outbox_status"] == "pending"
        assert d1["queue_status"] is None

        # Search, LIKE wildcard escaping, severity filter, and pagination.
        assert client.get("/api/v1/incidents?q=100%25", headers=read_headers).json()["total"] == 1
        assert client.get("/api/v1/incidents?severity=critical", headers=read_headers).json()["total"] == 1
        page1 = client.get("/api/v1/incidents?limit=1&offset=0", headers=read_headers).json()
        assert page1["total"] == 2 and page1["count"] == 1

        summary = client.get("/api/v1/dashboard/summary", headers=read_headers).json()
        assert summary["total_incidents"] == 2
        assert summary["outbox_by_status"]["pending"] == 2
        assert summary["by_severity"]["critical"] == 1
        assert summary["by_severity"]["low"] == 1

        # Dispatch and process via worker -> statuses update on read endpoint.
        queue = PostgresQueue(sessions, owner="test-worker")
        dispatcher = OutboxDispatcher(sessions, queue, owner="test-dispatcher")
        worker = EventWorker(sessions, queue)
        assert dispatcher.dispatch_one() is True
        assert worker.process_one(0) is True

        d_after = client.get(f"/api/v1/incidents/{id2}", headers=read_headers).json()
        d1_after = client.get(f"/api/v1/incidents/{id1}", headers=read_headers).json()
        statuses = {d_after["processing_status"], d1_after["processing_status"]}
        assert "processed" in statuses
        assert "published" in {d_after["outbox_status"], d1_after["outbox_status"]}
        assert client.get(f"/api/v1/incidents/{uuid4()}", headers=read_headers).status_code == 404
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()
