"""Isolated, zero-database demo store and FastAPI router for recruiter exploration.

All records are explicitly labeled as simulated CloudWatch sample data.
Demo endpoints NEVER access PostgreSQL, NEVER use production API keys,
and NEVER call external AWS or LLM services.
"""

import hashlib
import threading
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query
from pydantic import ValidationError

from sentinelops.incidents.schemas import (
    ALLOWED_INCIDENT_SEVERITIES,
    ALLOWED_INCIDENT_SORT_BY,
    ALLOWED_INCIDENT_STATUSES,
    ALLOWED_SORT_ORDERS,
    SEVERITY_RANK,
    IncidentSeverityFilter,
    IncidentSortBy,
    IncidentStatusFilter,
    SortOrder,
)
from sentinelops.ingestion.normalizer import normalize_cloudwatch_event

DEMO_DATA_LABEL = "DEMO DATA"
MAX_SUBMITTED_DEMO_INCIDENTS = 50


def _build_demo_processing(entry: dict[str, Any]) -> dict[str, Any]:
    """Return safe operational pipeline state for a simulated demo incident."""
    inc = entry["incident"]
    latest_run = inc.get("latest_evidence_run")
    inv = entry.get("investigation") or {}
    inv_run = inv.get("run")
    inv_report = inv.get("report")
    return {
        "simulated": True,
        "event_status": inc.get("processing_status"),
        "outbox_status": inc.get("outbox_status"),
        "queue_status": inc.get("queue_status"),
        "evidence_collection_available": True,
        "evidence_collection_status": latest_run["status"] if latest_run is not None else "none",
        "evidence_item_count": len(entry.get("evidence") or []),
        "investigation_available": True,
        "investigation_status": inv_run["status"] if inv_run is not None else "none",
        "has_investigation_report": inv_report is not None,
    }


def _enrich_demo_incident(entry: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of a demo incident with explicit DEMO DATA labeling and processing state."""
    payload = dict(entry["incident"])
    payload["is_demo"] = True
    payload["data_label"] = DEMO_DATA_LABEL
    payload["processing"] = _build_demo_processing(entry)
    return payload


def _demo_dedupe_key(event: Any) -> str:
    identity = f"{event.account_id}:{event.region}:{event.source}:{event.event_id}"
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _build_seed_records() -> list[dict[str, Any]]:
    """Return 5 deterministic simulated incidents showcasing SentinelOps lifecycle states."""
    return [
        {
            "incident": {
                "id": "11111111-demo-4000-8000-000000000001",
                "is_demo": True,
                "source": "aws.cloudwatch",
                "source_event_id": "demo-cw-payments-5xx-001",
                "deduplication_key": hashlib.sha256(
                    b"000000000000:us-east-1:aws.cloudwatch:demo-cw-payments-5xx-001"
                ).hexdigest(),
                "account_id": "000000000000",
                "region": "us-east-1",
                "alarm_name": "payments-api-5xx-rate",
                "resource_ref": "arn:aws:cloudwatch:us-east-1:000000000000:alarm:payments-api-5xx-rate",
                "severity": "critical",
                "status": "evidence_ready",
                "version": 3,
                "processing_status": "processed",
                "outbox_status": "published",
                "queue_status": "published",
                "description": "Threshold Crossed: 5xx error rate exceeded 3.0% for 2 consecutive 60s datapoints (simulated).",
                "opened_at": "2026-12-27T08:15:00+00:00",
                "updated_at": "2026-12-27T08:16:12+00:00",
                "latest_evidence_run": {
                    "id": "22222222-demo-4000-8000-000000000001",
                    "status": "complete",
                    "requested_collectors": 3,
                    "succeeded_collectors": 3,
                    "failed_collectors": 0,
                    "attempts": 1,
                    "started_at": "2026-12-27T08:15:09+00:00",
                    "completed_at": "2026-12-27T08:15:18+00:00",
                    "error_summary": None,
                },
            },
            "evidence": [
                {
                    "id": "33333333-demo-4000-8000-000000000001",
                    "run_id": "22222222-demo-4000-8000-000000000001",
                    "evidence_type": "alarm_metadata",
                    "provider": "aws (simulated)",
                    "collector_id": "aws.cloudwatch.alarm_metadata",
                    "collector_version": "1.0",
                    "resource_ref": "arn:aws:cloudwatch:us-east-1:000000000000:alarm:payments-api-5xx-rate",
                    "status": "collected",
                    "collected_at": "2026-12-27T08:15:11+00:00",
                    "observation_start": "2026-12-27T07:15:00+00:00",
                    "observation_end": "2026-12-27T08:25:00+00:00",
                    "payload": {
                        "simulated": True,
                        "AlarmName": "payments-api-5xx-rate",
                        "MetricName": "HTTPCode_Target_5XX_Count",
                        "Namespace": "AWS/ApplicationELB",
                        "Threshold": 3.0,
                        "EvaluationPeriods": 2,
                        "StateValue": "ALARM",
                    },
                    "payload_hash": hashlib.sha256(b"demo-ev-1").hexdigest(),
                    "truncated": False,
                    "error_code": None,
                    "error_message": None,
                    "provenance": {"simulated": True, "source": "demo_fixture"},
                },
                {
                    "id": "33333333-demo-4000-8000-000000000002",
                    "run_id": "22222222-demo-4000-8000-000000000001",
                    "evidence_type": "metric_observations",
                    "provider": "aws (simulated)",
                    "collector_id": "aws.cloudwatch.metric_observations",
                    "collector_version": "1.0",
                    "resource_ref": "arn:aws:cloudwatch:us-east-1:000000000000:alarm:payments-api-5xx-rate",
                    "status": "collected",
                    "collected_at": "2026-12-27T08:15:14+00:00",
                    "observation_start": "2026-12-27T07:15:00+00:00",
                    "observation_end": "2026-12-27T08:25:00+00:00",
                    "payload": {
                        "simulated": True,
                        "unit": "Percent",
                        "datapoints": [
                            {"timestamp": "2026-12-27T08:12:00Z", "average": 0.4},
                            {"timestamp": "2026-12-27T08:13:00Z", "average": 3.8},
                            {"timestamp": "2026-12-27T08:14:00Z", "average": 4.9},
                        ],
                    },
                    "payload_hash": hashlib.sha256(b"demo-ev-2").hexdigest(),
                    "truncated": False,
                    "error_code": None,
                    "error_message": None,
                    "provenance": {"simulated": True, "source": "demo_fixture"},
                },
                {
                    "id": "33333333-demo-4000-8000-000000000003",
                    "run_id": "22222222-demo-4000-8000-000000000001",
                    "evidence_type": "alarm_history",
                    "provider": "aws (simulated)",
                    "collector_id": "aws.cloudwatch.alarm_history",
                    "collector_version": "1.0",
                    "resource_ref": "arn:aws:cloudwatch:us-east-1:000000000000:alarm:payments-api-5xx-rate",
                    "status": "collected",
                    "collected_at": "2026-12-27T08:15:17+00:00",
                    "observation_start": "2026-12-27T07:15:00+00:00",
                    "observation_end": "2026-12-27T08:25:00+00:00",
                    "payload": {
                        "simulated": True,
                        "transitions": [
                            {"from": "OK", "to": "ALARM", "at": "2026-12-27T08:15:00Z"},
                        ],
                    },
                    "payload_hash": hashlib.sha256(b"demo-ev-3").hexdigest(),
                    "truncated": False,
                    "error_code": None,
                    "error_message": None,
                    "provenance": {"simulated": True, "source": "demo_fixture"},
                },
            ],
            "investigation": {
                "run": {
                    "id": "44444444-demo-4000-8000-000000000001",
                    "incident_id": "11111111-demo-4000-8000-000000000001",
                    "evidence_run_id": "22222222-demo-4000-8000-000000000001",
                    "idempotency_key": hashlib.sha256(b"demo-inv-1").hexdigest(),
                    "evidence_completeness": "complete",
                    "status": "completed",
                    "provider_id": "fake",
                    "model_id": "fake-deterministic-v1",
                    "prompt_version": "1.0",
                    "schema_version": "1.0",
                    "attempts": 1,
                    "validation_attempts": 1,
                    "prompt_bytes": 2480,
                    "response_bytes": 1820,
                    "latency_ms": 14,
                    "error_code": None,
                    "error_summary": None,
                    "started_at": "2026-12-27T08:15:19+00:00",
                    "completed_at": "2026-12-27T08:15:19+00:00",
                    "created_at": "2026-12-27T08:15:19+00:00",
                    "updated_at": "2026-12-27T08:15:19+00:00",
                    "simulated": True,
                },
                "report": {
                    "id": "55555555-demo-4000-8000-000000000001",
                    "run_id": "44444444-demo-4000-8000-000000000001",
                    "incident_id": "11111111-demo-4000-8000-000000000001",
                    "summary": "Deterministic sample investigation for alarm 'payments-api-5xx-rate' with 3 usable simulated evidence items (completeness=complete). Not generated by a live LLM.",
                    "overall_confidence": "medium",
                    "grounding_status": "verified",
                    "schema_version": "1.0",
                    "report_hash": hashlib.sha256(b"demo-report-1").hexdigest(),
                    "cited_evidence_ids": [
                        "33333333-demo-4000-8000-000000000001",
                        "33333333-demo-4000-8000-000000000002",
                        "33333333-demo-4000-8000-000000000003",
                    ],
                    "created_at": "2026-12-27T08:15:19+00:00",
                    "simulated": True,
                },
                "findings": [
                    {
                        "id": "66666666-demo-4000-8000-000000000001",
                        "kind": "observed_fact",
                        "ordinal": 0,
                        "statement": "Alarm metadata recorded threshold 3.0% with state ALARM for payments-api-5xx-rate.",
                        "confidence": "high",
                        "evidence_ids": ["33333333-demo-4000-8000-000000000001"],
                    },
                    {
                        "id": "66666666-demo-4000-8000-000000000002",
                        "kind": "observed_fact",
                        "ordinal": 1,
                        "statement": "Simulated 5xx rate increased from 0.4% (08:12Z) to 3.8% (08:13Z) and 4.9% (08:14Z).",
                        "confidence": "high",
                        "evidence_ids": ["33333333-demo-4000-8000-000000000002"],
                    },
                    {
                        "id": "66666666-demo-4000-8000-000000000003",
                        "kind": "hypothesis",
                        "ordinal": 0,
                        "statement": "Abrupt 5xx jump correlates with a possible upstream dependency timeout or recent deployment (requires operator confirmation).",
                        "confidence": "low",
                        "evidence_ids": [
                            "33333333-demo-4000-8000-000000000002",
                            "33333333-demo-4000-8000-000000000003",
                        ],
                    },
                    {
                        "id": "66666666-demo-4000-8000-000000000004",
                        "kind": "diagnostic_step",
                        "ordinal": 0,
                        "statement": "Inspect recent deployment history and ALB target-group health checks (read-only).",
                        "confidence": None,
                        "evidence_ids": [],
                        "read_only": True,
                    },
                ],
            },
        },
        {
            "incident": {
                "id": "11111111-demo-4000-8000-000000000002",
                "is_demo": True,
                "source": "aws.cloudwatch",
                "source_event_id": "demo-cw-orders-db-cpu-002",
                "deduplication_key": hashlib.sha256(
                    b"000000000000:us-west-2:aws.cloudwatch:demo-cw-orders-db-cpu-002"
                ).hexdigest(),
                "account_id": "000000000000",
                "region": "us-west-2",
                "alarm_name": "orders-db-cpu-high",
                "resource_ref": "arn:aws:cloudwatch:us-west-2:000000000000:alarm:orders-db-cpu-high",
                "severity": "critical",
                "status": "evidence_partial",
                "version": 2,
                "processing_status": "processed",
                "outbox_status": "published",
                "queue_status": "published",
                "description": "CPUUtilization exceeded 85% over 3 evaluation periods (simulated).",
                "opened_at": "2026-12-27T07:40:00+00:00",
                "updated_at": "2026-12-27T07:41:05+00:00",
                "latest_evidence_run": {
                    "id": "22222222-demo-4000-8000-000000000002",
                    "status": "partial",
                    "requested_collectors": 3,
                    "succeeded_collectors": 2,
                    "failed_collectors": 1,
                    "attempts": 2,
                    "started_at": "2026-12-27T07:40:10+00:00",
                    "completed_at": "2026-12-27T07:40:38+00:00",
                    "error_summary": "alarm_history collector returned simulated AccessDenied",
                },
            },
            "evidence": [
                {
                    "id": "33333333-demo-4000-8000-000000000004",
                    "run_id": "22222222-demo-4000-8000-000000000002",
                    "evidence_type": "metric_observations",
                    "provider": "aws (simulated)",
                    "collector_id": "aws.cloudwatch.metric_observations",
                    "collector_version": "1.0",
                    "resource_ref": "arn:aws:cloudwatch:us-west-2:000000000000:alarm:orders-db-cpu-high",
                    "status": "collected",
                    "collected_at": "2026-12-27T07:40:20+00:00",
                    "observation_start": "2026-12-27T06:40:00+00:00",
                    "observation_end": "2026-12-27T07:50:00+00:00",
                    "payload": {
                        "simulated": True,
                        "unit": "Percent",
                        "datapoints": [
                            {"timestamp": "2026-12-27T07:37:00Z", "average": 88.2},
                            {"timestamp": "2026-12-27T07:38:00Z", "average": 91.4},
                        ],
                    },
                    "payload_hash": hashlib.sha256(b"demo-ev-4").hexdigest(),
                    "truncated": False,
                    "error_code": None,
                    "error_message": None,
                    "provenance": {"simulated": True, "source": "demo_fixture"},
                },
                {
                    "id": "33333333-demo-4000-8000-000000000005",
                    "run_id": "22222222-demo-4000-8000-000000000002",
                    "evidence_type": "alarm_history",
                    "provider": "aws (simulated)",
                    "collector_id": "aws.cloudwatch.alarm_history",
                    "collector_version": "1.0",
                    "resource_ref": "arn:aws:cloudwatch:us-west-2:000000000000:alarm:orders-db-cpu-high",
                    "status": "failed",
                    "collected_at": "2026-12-27T07:40:30+00:00",
                    "observation_start": None,
                    "observation_end": None,
                    "payload": {"simulated": True},
                    "payload_hash": hashlib.sha256(b"demo-ev-5").hexdigest(),
                    "truncated": False,
                    "error_code": "AccessDenied",
                    "error_message": "Simulated IAM denial for DescribeAlarmHistory",
                    "provenance": {"simulated": True, "source": "demo_fixture"},
                },
            ],
            "investigation": {
                "run": {
                    "id": "44444444-demo-4000-8000-000000000002",
                    "incident_id": "11111111-demo-4000-8000-000000000002",
                    "evidence_run_id": "22222222-demo-4000-8000-000000000002",
                    "idempotency_key": hashlib.sha256(b"demo-inv-2").hexdigest(),
                    "evidence_completeness": "partial",
                    "status": "completed_limited",
                    "provider_id": "fake",
                    "model_id": "fake-deterministic-v1",
                    "prompt_version": "1.0",
                    "schema_version": "1.0",
                    "attempts": 1,
                    "validation_attempts": 1,
                    "prompt_bytes": 1620,
                    "response_bytes": 1210,
                    "latency_ms": 9,
                    "error_code": None,
                    "error_summary": None,
                    "started_at": "2026-12-27T07:40:40+00:00",
                    "completed_at": "2026-12-27T07:40:40+00:00",
                    "created_at": "2026-12-27T07:40:40+00:00",
                    "updated_at": "2026-12-27T07:40:40+00:00",
                    "simulated": True,
                },
                "report": {
                    "id": "55555555-demo-4000-8000-000000000002",
                    "run_id": "44444444-demo-4000-8000-000000000002",
                    "incident_id": "11111111-demo-4000-8000-000000000002",
                    "summary": "Limited deterministic sample investigation: CPU rose above 90%, but alarm_history evidence failed (AccessDenied). Confidence capped at low.",
                    "overall_confidence": "low",
                    "grounding_status": "verified_limited",
                    "schema_version": "1.0",
                    "report_hash": hashlib.sha256(b"demo-report-2").hexdigest(),
                    "cited_evidence_ids": ["33333333-demo-4000-8000-000000000004"],
                    "created_at": "2026-12-27T07:40:40+00:00",
                    "simulated": True,
                },
                "findings": [
                    {
                        "id": "66666666-demo-4000-8000-000000000005",
                        "kind": "observed_fact",
                        "ordinal": 0,
                        "statement": "Simulated database CPU reached 91.4% at 07:38Z.",
                        "confidence": "medium",
                        "evidence_ids": ["33333333-demo-4000-8000-000000000004"],
                    },
                    {
                        "id": "66666666-demo-4000-8000-000000000006",
                        "kind": "diagnostic_step",
                        "ordinal": 0,
                        "statement": "Check slow-query statistics and active lock waits in read-only replica view.",
                        "confidence": None,
                        "evidence_ids": [],
                        "read_only": True,
                    },
                ],
            },
        },
        {
            "incident": {
                "id": "11111111-demo-4000-8000-000000000003",
                "is_demo": True,
                "source": "aws.cloudwatch",
                "source_event_id": "demo-cw-checkout-throttles-003",
                "deduplication_key": hashlib.sha256(
                    b"000000000000:eu-west-1:aws.cloudwatch:demo-cw-checkout-throttles-003"
                ).hexdigest(),
                "account_id": "000000000000",
                "region": "eu-west-1",
                "alarm_name": "checkout-lambda-throttles",
                "resource_ref": "arn:aws:cloudwatch:eu-west-1:000000000000:alarm:checkout-lambda-throttles",
                "severity": "critical",
                "status": "received",
                "version": 1,
                "processing_status": "accepted",
                "outbox_status": "pending",
                "queue_status": None,
                "description": "Lambda Throttles > 5 for 1 minute (simulated event awaiting dispatcher).",
                "opened_at": "2026-12-27T09:05:00+00:00",
                "updated_at": "2026-12-27T09:05:00+00:00",
                "latest_evidence_run": None,
            },
            "evidence": [],
            "investigation": {"run": None, "report": None, "findings": []},
        },
        {
            "incident": {
                "id": "11111111-demo-4000-8000-000000000004",
                "is_demo": True,
                "source": "aws.cloudwatch",
                "source_event_id": "demo-cw-auth-p99-ok-004",
                "deduplication_key": hashlib.sha256(
                    b"000000000000:us-east-1:aws.cloudwatch:demo-cw-auth-p99-ok-004"
                ).hexdigest(),
                "account_id": "000000000000",
                "region": "us-east-1",
                "alarm_name": "auth-service-p99-latency",
                "resource_ref": "arn:aws:cloudwatch:us-east-1:000000000000:alarm:auth-service-p99-latency",
                "severity": "low",
                "status": "evidence_ready",
                "version": 2,
                "processing_status": "processed",
                "outbox_status": "published",
                "queue_status": "published",
                "description": "Alarm transitioned back to OK — p99 latency returned below 250ms (simulated).",
                "opened_at": "2026-12-27T06:20:00+00:00",
                "updated_at": "2026-12-27T06:21:10+00:00",
                "latest_evidence_run": {
                    "id": "22222222-demo-4000-8000-000000000004",
                    "status": "complete",
                    "requested_collectors": 3,
                    "succeeded_collectors": 3,
                    "failed_collectors": 0,
                    "attempts": 1,
                    "started_at": "2026-12-27T06:20:05+00:00",
                    "completed_at": "2026-12-27T06:20:14+00:00",
                    "error_summary": None,
                },
            },
            "evidence": [],
            "investigation": {"run": None, "report": None, "findings": []},
        },
        {
            "incident": {
                "id": "11111111-demo-4000-8000-000000000005",
                "is_demo": True,
                "source": "aws.cloudwatch",
                "source_event_id": "demo-cw-inventory-cache-005",
                "deduplication_key": hashlib.sha256(
                    b"000000000000:ap-south-1:aws.cloudwatch:demo-cw-inventory-cache-005"
                ).hexdigest(),
                "account_id": "000000000000",
                "region": "ap-south-1",
                "alarm_name": "inventory-cache-evictions",
                "resource_ref": "arn:aws:cloudwatch:ap-south-1:000000000000:alarm:inventory-cache-evictions",
                "severity": "unknown",
                "status": "evidence_unsupported",
                "version": 2,
                "processing_status": "processed",
                "outbox_status": "published",
                "queue_status": "published",
                "description": "Alarm entered INSUFFICIENT_DATA state (simulated).",
                "opened_at": "2026-12-27T05:10:00+00:00",
                "updated_at": "2026-12-27T05:10:22+00:00",
                "latest_evidence_run": {
                    "id": "22222222-demo-4000-8000-000000000005",
                    "status": "unsupported",
                    "requested_collectors": 0,
                    "succeeded_collectors": 0,
                    "failed_collectors": 0,
                    "attempts": 1,
                    "started_at": "2026-12-27T05:10:08+00:00",
                    "completed_at": "2026-12-27T05:10:09+00:00",
                    "error_summary": "No collector registered for simulated region allowlist",
                },
            },
            "evidence": [],
            "investigation": {"run": None, "report": None, "findings": []},
        },
    ]


class IsolatedDemoStore:
    """Thread-safe bounded in-memory demo store completely isolated from PostgreSQL."""

    def __init__(self, *, max_submitted: int = MAX_SUBMITTED_DEMO_INCIDENTS) -> None:
        self._lock = threading.Lock()
        self._max_submitted = max_submitted
        self._seeds: dict[str, dict[str, Any]] = {}
        self._seed_by_dedupe: dict[str, str] = {}
        for entry in _build_seed_records():
            inc_id = entry["incident"]["id"]
            self._seeds[inc_id] = entry
            self._seed_by_dedupe[entry["incident"]["deduplication_key"]] = inc_id
        self._submitted: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._submitted_by_dedupe: dict[str, str] = {}

    def _all_entries(self) -> list[dict[str, Any]]:
        entries = list(self._submitted.values()) + list(self._seeds.values())
        entries.sort(key=lambda e: e["incident"]["opened_at"], reverse=True)
        return entries

    def list_incidents(
        self,
        *,
        limit: int = 20,
        offset: int = 0,
        status: str | None = None,
        severity: str | None = None,
        query: str | None = None,
        sort_by: str = "opened_at",
        sort_order: str = "desc",
    ) -> tuple[list[dict[str, Any]], int]:
        if sort_by not in ALLOWED_INCIDENT_SORT_BY:
            raise ValueError(f"Unsupported sort_by field: {sort_by!r}")
        if sort_order not in ALLOWED_SORT_ORDERS:
            raise ValueError(f"Unsupported sort_order: {sort_order!r}")
        needle = query.strip().lower() if query and query.strip() else None
        status_filter = status.strip() if status and status.strip() else None
        if status_filter is not None and status_filter not in ALLOWED_INCIDENT_STATUSES:
            raise ValueError(f"Unsupported status filter: {status_filter!r}")
        severity_filter = severity.strip() if severity and severity.strip() else None
        if severity_filter is not None and severity_filter not in ALLOWED_INCIDENT_SEVERITIES:
            raise ValueError(f"Unsupported severity filter: {severity_filter!r}")

        bounded_offset = max(0, offset)
        bounded_limit = max(1, min(limit, MAX_SUBMITTED_DEMO_INCIDENTS))
        reverse = sort_order == "desc"

        with self._lock:
            matched = []
            for entry in self._all_entries():
                inc = entry["incident"]
                if status_filter and inc["status"] != status_filter:
                    continue
                if severity_filter and inc["severity"] != severity_filter:
                    continue
                if needle:
                    haystack = " ".join(
                        [
                            inc["alarm_name"],
                            inc["resource_ref"],
                            inc["source_event_id"],
                            inc["region"],
                            inc["account_id"],
                        ]
                    ).lower()
                    if needle not in haystack:
                        continue
                matched.append(entry)

            if sort_by == "severity":
                matched.sort(
                    key=lambda e: (SEVERITY_RANK.get(e["incident"]["severity"], 0), e["incident"]["id"]),
                    reverse=reverse,
                )
            else:
                matched.sort(
                    key=lambda e: (e["incident"][sort_by], e["incident"]["id"]),
                    reverse=reverse,
                )
            total = len(matched)
            page = [_enrich_demo_incident(entry) for entry in matched[bounded_offset : bounded_offset + bounded_limit]]
            return page, total

    def get_summary(self) -> dict[str, Any]:
        with self._lock:
            all_entries = self._all_entries()
            by_status: dict[str, int] = {}
            by_severity: dict[str, int] = {}
            outbox_by_status: dict[str, int] = {}
            queue_by_state: dict[str, int] = {}
            events_by_processing: dict[str, int] = {}
            evidence_runs_by_status: dict[str, int] = {}
            evidence_items_total = 0
            investigation_runs_by_status: dict[str, int] = {}
            investigation_reports_total = 0
            for entry in all_entries:
                inc = entry["incident"]
                by_status[inc["status"]] = by_status.get(inc["status"], 0) + 1
                by_severity[inc["severity"]] = by_severity.get(inc["severity"], 0) + 1
                if inc.get("outbox_status"):
                    outbox_by_status[inc["outbox_status"]] = (
                        outbox_by_status.get(inc["outbox_status"], 0) + 1
                    )
                if inc.get("queue_status"):
                    queue_by_state[inc["queue_status"]] = (
                        queue_by_state.get(inc["queue_status"], 0) + 1
                    )
                if inc.get("processing_status"):
                    events_by_processing[inc["processing_status"]] = (
                        events_by_processing.get(inc["processing_status"], 0) + 1
                    )
                latest_ev_run = inc.get("latest_evidence_run")
                if latest_ev_run is not None:
                    ev_status = latest_ev_run["status"]
                    evidence_runs_by_status[ev_status] = evidence_runs_by_status.get(ev_status, 0) + 1
                evidence_items_total += len(entry.get("evidence") or [])
                inv = entry.get("investigation") or {}
                inv_run = inv.get("run")
                if inv_run is not None:
                    inv_status = inv_run["status"]
                    investigation_runs_by_status[inv_status] = (
                        investigation_runs_by_status.get(inv_status, 0) + 1
                    )
                if inv.get("report") is not None:
                    investigation_reports_total += 1
            return {
                "is_demo": True,
                "data_label": DEMO_DATA_LABEL,
                "total_incidents": len(all_entries),
                "by_status": by_status,
                "by_severity": by_severity,
                "outbox_by_status": outbox_by_status,
                "queue_by_state": queue_by_state,
                "events_by_processing_status": events_by_processing,
                "evidence_runs_total": sum(evidence_runs_by_status.values()),
                "evidence_runs_by_status": evidence_runs_by_status,
                "evidence_items_total": evidence_items_total,
                "investigation_runs_total": sum(investigation_runs_by_status.values()),
                "investigation_runs_by_status": investigation_runs_by_status,
                "investigation_reports_total": investigation_reports_total,
                "recent_incidents": [_enrich_demo_incident(e) for e in all_entries[:5]],
            }

    def get_entry(self, incident_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._submitted.get(incident_id) or self._seeds.get(incident_id)

    def ingest_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        event = normalize_cloudwatch_event(payload)
        key = _demo_dedupe_key(event)
        with self._lock:
            existing_id = self._seed_by_dedupe.get(key) or self._submitted_by_dedupe.get(key)
            if existing_id is not None:
                return {
                    "is_demo": True,
                    "data_label": DEMO_DATA_LABEL,
                    "event_id": event.event_id,
                    "deduplication_key": key,
                    "incident_id": existing_id,
                    "status": "duplicate",
                    "message": "Simulated event already processed in demo store (no production DB write)",
                }
            while len(self._submitted) >= self._max_submitted:
                evicted_id, evicted = self._submitted.popitem(last=False)
                self._submitted_by_dedupe.pop(evicted["incident"]["deduplication_key"], None)
            inc_id = str(uuid4())
            now_iso = datetime.now(timezone.utc).isoformat()
            entry = {
                "incident": {
                    "id": inc_id,
                    "is_demo": True,
                    "source": event.source,
                    "source_event_id": event.event_id,
                    "deduplication_key": key,
                    "account_id": event.account_id,
                    "region": event.region,
                    "alarm_name": event.alarm_name,
                    "resource_ref": event.resource_identifier,
                    "severity": event.severity,
                    "status": "received",
                    "version": 1,
                    "processing_status": "accepted",
                    "outbox_status": "pending",
                    "queue_status": None,
                    "description": event.description,
                    "opened_at": event.occurred_at.isoformat(),
                    "updated_at": now_iso,
                    "latest_evidence_run": None,
                },
                "evidence": [],
                "investigation": {"run": None, "report": None, "findings": []},
            }
            self._submitted[inc_id] = entry
            self._submitted_by_dedupe[key] = inc_id
            return {
                "is_demo": True,
                "data_label": DEMO_DATA_LABEL,
                "event_id": event.event_id,
                "deduplication_key": key,
                "incident_id": inc_id,
                "status": "accepted",
                "message": "Simulated incident stored in ephemeral demo memory (no production DB write)",
            }


def create_demo_router(store: IsolatedDemoStore | None = None) -> APIRouter:
    """Build an isolated /api/demo router with zero database dependencies."""
    demo_store = store or IsolatedDemoStore()
    router = APIRouter(prefix="/api/demo", tags=["demo"])

    @router.get("/summary")
    def demo_summary() -> dict[str, Any]:
        return demo_store.get_summary()

    @router.get("/incidents")
    def demo_list_incidents(
        limit: int = Query(default=20, ge=1, le=50),
        offset: int = Query(default=0, ge=0),
        status: IncidentStatusFilter | None = Query(default=None),
        severity: IncidentSeverityFilter | None = Query(default=None),
        q: str | None = Query(default=None, max_length=128),
        sort_by: IncidentSortBy = Query(default="opened_at"),
        sort_order: SortOrder = Query(default="desc"),
    ) -> dict[str, Any]:
        try:
            items, total = demo_store.list_incidents(
                limit=limit,
                offset=offset,
                status=status,
                severity=severity,
                query=q,
                sort_by=sort_by,
                sort_order=sort_order,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail={"message": str(exc)}) from exc
        return {
            "is_demo": True,
            "data_label": DEMO_DATA_LABEL,
            "limit": limit,
            "offset": offset,
            "total": total,
            "count": len(items),
            "has_more": offset + len(items) < total,
            "sort_by": sort_by,
            "sort_order": sort_order,
            "items": items,
        }

    @router.get("/incidents/{incident_id}")
    def demo_get_incident(incident_id: str) -> dict[str, Any]:
        entry = demo_store.get_entry(incident_id)
        if entry is None:
            raise HTTPException(status_code=404, detail={"message": "Demo incident not found"})
        return _enrich_demo_incident(entry)

    @router.get("/incidents/{incident_id}/evidence")
    def demo_get_evidence(
        incident_id: str,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        entry = demo_store.get_entry(incident_id)
        if entry is None:
            raise HTTPException(status_code=404, detail={"message": "Demo incident not found"})
        items = entry["evidence"][offset : offset + limit]
        return {
            "is_demo": True,
            "data_label": DEMO_DATA_LABEL,
            "incident_id": incident_id,
            "limit": limit,
            "offset": offset,
            "count": len(items),
            "items": items,
        }

    @router.get("/incidents/{incident_id}/investigation")
    def demo_get_investigation(incident_id: str) -> dict[str, Any]:
        entry = demo_store.get_entry(incident_id)
        if entry is None:
            raise HTTPException(status_code=404, detail={"message": "Demo incident not found"})
        inv = entry["investigation"]
        return {
            "is_demo": True,
            "data_label": DEMO_DATA_LABEL,
            "incident_id": incident_id,
            "run": inv["run"],
            "report": inv["report"],
            "findings": inv["findings"],
        }

    @router.get("/incidents/{incident_id}/investigations")
    def demo_list_investigations(incident_id: str) -> dict[str, Any]:
        entry = demo_store.get_entry(incident_id)
        if entry is None:
            raise HTTPException(status_code=404, detail={"message": "Demo incident not found"})
        run = entry["investigation"]["run"]
        items = [run] if run is not None else []
        return {
            "is_demo": True,
            "data_label": DEMO_DATA_LABEL,
            "incident_id": incident_id,
            "limit": 20,
            "offset": 0,
            "count": len(items),
            "items": items,
        }

    @router.post("/events/cloudwatch")
    def demo_ingest_cloudwatch(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return demo_store.ingest_event(payload)
        except ValidationError as exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "message": "CloudWatch event validation failed",
                    "errors": exc.errors(include_context=False),
                },
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail={"message": str(exc)}) from exc

    return router
