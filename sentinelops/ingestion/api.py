"""FastAPI application with central scoped API-key auth, limits, and read/ingest routes."""

import hashlib
import logging
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DataError
from sqlalchemy.orm import Session, sessionmaker

from sentinelops.config.settings import ApiSecuritySettings, SecurityConfigurationError
from sentinelops.database.repository import IncidentRepository
from sentinelops.database.session import get_session
from sentinelops.evidence.repository import EvidenceRepository
from sentinelops.incidents.schemas import IncidentCreateRequest, IngestionResponse
from sentinelops.incidents.service import PersistentIncidentService
from sentinelops.ingestion.normalizer import normalize_cloudwatch_event
from sentinelops.ingestion.security import (
    InProcessRateLimiter,
    RateLimitMiddleware,
    RequestBodyLimitMiddleware,
    SecurityHeadersMiddleware,
    make_auth_dependency,
)
from sentinelops.investigation.repository import InvestigationRepository

logger = logging.getLogger("sentinelops.ingestion")


def deduplication_key(event: Any) -> str:
    """Stable identity for a provider event, independent of JSON key ordering."""
    identity = f"{event.account_id}:{event.region}:{event.source}:{event.event_id}"
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _serialize_investigation_run(run: Any) -> dict[str, Any]:
    return {
        "id": str(run.id),
        "incident_id": str(run.incident_id),
        "evidence_run_id": str(run.evidence_run_id) if run.evidence_run_id else None,
        "idempotency_key": run.idempotency_key,
        "evidence_completeness": run.evidence_completeness,
        "status": run.status,
        "provider_id": run.provider_id,
        "model_id": run.model_id,
        "prompt_version": run.prompt_version,
        "schema_version": run.schema_version,
        "attempts": run.attempts,
        "validation_attempts": run.validation_attempts,
        "prompt_bytes": run.prompt_bytes,
        "response_bytes": run.response_bytes,
        "latency_ms": run.latency_ms,
        "error_code": run.error_code,
        "error_summary": run.error_summary,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "completed_at": run.completed_at.isoformat() if run.completed_at else None,
        "created_at": run.created_at.isoformat(),
        "updated_at": run.updated_at.isoformat(),
    }


def _serialize_investigation_report(report: Any) -> dict[str, Any]:
    return {
        "id": str(report.id),
        "run_id": str(report.run_id),
        "incident_id": str(report.incident_id),
        "summary": report.summary,
        "overall_confidence": report.overall_confidence,
        "report": report.report_json,
        "report_hash": report.report_hash,
        "cited_evidence_ids": report.cited_evidence_ids,
        "grounding_status": report.grounding_status,
        "schema_version": report.schema_version,
        "created_at": report.created_at.isoformat(),
    }


def _serialize_investigation_finding(finding: Any) -> dict[str, Any]:
    return {
        "id": str(finding.id),
        "report_id": str(finding.report_id),
        "incident_id": str(finding.incident_id),
        "kind": finding.kind,
        "ordinal": finding.ordinal,
        "statement": finding.statement,
        "confidence": finding.confidence,
        "evidence_ids": finding.evidence_ids,
    }


def create_app(
    session_factory: sessionmaker[Session],
    *,
    lifespan=None,
    security_settings: ApiSecuritySettings | None = None,
    rate_limiter: InProcessRateLimiter | None = None,
) -> FastAPI:
    if security_settings is None:
        raise SecurityConfigurationError(
            "security_settings is required; pass ApiSecuritySettings explicitly"
        )

    docs_url = "/docs" if security_settings.enable_docs else None
    redoc_url = "/redoc" if security_settings.enable_docs else None
    openapi_url = "/openapi.json" if security_settings.enable_docs else None

    app = FastAPI(
        title="SentinelOps Ingestion",
        version="0.2.0",
        lifespan=lifespan,
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url=openapi_url,
    )
    service = PersistentIncidentService(IncidentRepository())
    evidence_repo = EvidenceRepository()
    investigation_repo = InvestigationRepository()
    app.state.session_factory = session_factory
    app.state.security_settings = security_settings

    # Middleware order: Starlette runs the last-added middleware outermost.
    # Request flow: SecurityHeaders -> CORS -> RateLimit -> RequestBodyLimit -> routes.
    limiter = rate_limiter or InProcessRateLimiter(
        max_buckets=security_settings.rate_limit_max_buckets
    )
    app.add_middleware(
        RequestBodyLimitMiddleware,
        max_bytes=security_settings.max_request_bytes,
    )
    app.add_middleware(RateLimitMiddleware, settings=security_settings, limiter=limiter)
    if security_settings.allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(security_settings.allowed_origins),
            allow_credentials=False,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "X-API-Key"],
        )
    app.add_middleware(
        SecurityHeadersMiddleware,
        production=(security_settings.env == "production"),
    )

    def session_dependency():
        yield from get_session(session_factory)

    def _readiness_response(session: Session) -> JSONResponse:
        try:
            session.execute(text("SELECT 1"))
        except Exception:
            logger.exception("database readiness check failed")
            return JSONResponse(
                status_code=503,
                content={"status": "unavailable", "database": "unavailable"},
            )
        return JSONResponse(
            status_code=200,
            content={"status": "ok", "database": "ok"},
        )

    # Public health endpoints (unauthenticated and exempt from rate limiting).
    @app.get("/health/live")
    def health_live() -> dict[str, str]:
        return {"status": "alive"}

    @app.get("/health/ready")
    def health_ready(session: Session = Depends(session_dependency)) -> JSONResponse:
        return _readiness_response(session)

    @app.get("/health")
    def health(session: Session = Depends(session_dependency)) -> JSONResponse:
        return _readiness_response(session)

    # Centrally protected routers ensure no /api/v1/* route can accidentally become public.
    ingest_router = APIRouter(
        prefix="/api/v1",
        dependencies=[Depends(make_auth_dependency(security_settings, "ingest"))],
    )
    read_router = APIRouter(
        prefix="/api/v1",
        dependencies=[Depends(make_auth_dependency(security_settings, "read"))],
    )

    @ingest_router.post("/events/cloudwatch", response_model=IngestionResponse)
    def ingest_cloudwatch(
        payload: dict[str, Any],
        session: Session = Depends(session_dependency),
    ) -> IngestionResponse:
        try:
            event = normalize_cloudwatch_event(payload)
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

        key = deduplication_key(event)
        try:
            result = service.create_from_event(
                session, IncidentCreateRequest(event=event, idempotency_key=key)
            )
        except DataError as exc:
            logger.warning(
                "incident persistence rejected invalid data",
                extra={"event_id": event.event_id, "deduplication_key": key},
            )
            raise HTTPException(
                status_code=422,
                detail={"message": "Event data failed persistence constraints"},
            ) from exc
        except Exception as exc:
            logger.exception(
                "incident persistence failed",
                extra={"event_id": event.event_id, "deduplication_key": key},
            )
            raise HTTPException(
                status_code=503, detail={"message": "Incident persistence unavailable"}
            ) from exc
        return IngestionResponse(
            event_id=event.event_id,
            deduplication_key=key,
            incident_id=str(result.incident_id),
            status="duplicate" if result.duplicate else "accepted",
            message="Event already processed" if result.duplicate else "Incident created",
        )

    @read_router.get("/incidents/{incident_id}")
    def get_incident(
        incident_id: UUID,
        session: Session = Depends(session_dependency),
    ) -> dict[str, Any]:
        try:
            incident, latest_run = evidence_repo.get_incident(session, incident_id)
        except Exception as exc:
            logger.exception("incident lookup failed", extra={"incident_id": str(incident_id)})
            raise HTTPException(status_code=503, detail={"message": "Incident storage unavailable"}) from exc
        if incident is None:
            raise HTTPException(status_code=404, detail={"message": "Incident not found"})
        run_summary = None
        if latest_run is not None:
            run_summary = {
                "id": str(latest_run.id),
                "status": latest_run.status,
                "requested_collectors": latest_run.requested_collectors,
                "succeeded_collectors": latest_run.succeeded_collectors,
                "failed_collectors": latest_run.failed_collectors,
                "attempts": latest_run.attempts,
                "started_at": latest_run.started_at.isoformat() if latest_run.started_at else None,
                "completed_at": latest_run.completed_at.isoformat() if latest_run.completed_at else None,
                "error_summary": latest_run.error_summary,
            }
        return {
            "id": str(incident.id),
            "source": incident.source,
            "source_event_id": incident.source_event_id,
            "deduplication_key": incident.dedupe_key,
            "account_id": incident.account_id,
            "region": incident.region,
            "alarm_name": incident.alarm_name,
            "resource_ref": incident.resource_ref,
            "severity": incident.severity,
            "status": incident.status,
            "version": incident.version,
            "opened_at": incident.opened_at.isoformat(),
            "updated_at": incident.updated_at.isoformat(),
            "latest_evidence_run": run_summary,
        }

    @read_router.get("/incidents/{incident_id}/evidence")
    def get_incident_evidence(
        incident_id: UUID,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        session: Session = Depends(session_dependency),
    ) -> dict[str, Any]:
        try:
            incident, _ = evidence_repo.get_incident(session, incident_id)
            if incident is None:
                raise HTTPException(status_code=404, detail={"message": "Incident not found"})
            items = evidence_repo.list_evidence(session, incident_id, limit=limit, offset=offset)
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("evidence lookup failed", extra={"incident_id": str(incident_id)})
            raise HTTPException(status_code=503, detail={"message": "Evidence storage unavailable"}) from exc
        return {
            "incident_id": str(incident_id),
            "limit": limit,
            "offset": offset,
            "count": len(items),
            "items": [
                {
                    "id": str(item.id),
                    "run_id": str(item.run_id),
                    "evidence_type": item.evidence_type,
                    "provider": item.provider,
                    "collector_id": item.collector_id,
                    "collector_version": item.collector_version,
                    "resource_ref": item.resource_ref,
                    "status": item.status,
                    "collected_at": item.collected_at.isoformat(),
                    "observation_start": item.observation_start.isoformat() if item.observation_start else None,
                    "observation_end": item.observation_end.isoformat() if item.observation_end else None,
                    "payload": item.payload_json,
                    "payload_hash": item.payload_hash,
                    "truncated": item.truncated,
                    "error_code": item.error_code,
                    "error_message": item.error_message,
                    "provenance": item.provenance_json,
                }
                for item in items
            ],
        }

    @read_router.get("/incidents/{incident_id}/investigations")
    def list_incident_investigations(
        incident_id: UUID,
        limit: int = Query(default=20, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
        session: Session = Depends(session_dependency),
    ) -> dict[str, Any]:
        try:
            incident, _ = evidence_repo.get_incident(session, incident_id)
            if incident is None:
                raise HTTPException(status_code=404, detail={"message": "Incident not found"})
            runs = investigation_repo.list_runs_for_incident(
                session, incident_id, limit=limit, offset=offset
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("investigation list lookup failed", extra={"incident_id": str(incident_id)})
            raise HTTPException(status_code=503, detail={"message": "Investigation storage unavailable"}) from exc
        return {
            "incident_id": str(incident_id),
            "limit": limit,
            "offset": offset,
            "count": len(runs),
            "items": [_serialize_investigation_run(run) for run in runs],
        }

    @read_router.get("/incidents/{incident_id}/investigation")
    def get_latest_incident_investigation(
        incident_id: UUID,
        session: Session = Depends(session_dependency),
    ) -> dict[str, Any]:
        try:
            incident, _ = evidence_repo.get_incident(session, incident_id)
            if incident is None:
                raise HTTPException(status_code=404, detail={"message": "Incident not found"})
            run, report, findings = investigation_repo.get_latest_run_with_report(session, incident_id)
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("latest investigation lookup failed", extra={"incident_id": str(incident_id)})
            raise HTTPException(status_code=503, detail={"message": "Investigation storage unavailable"}) from exc
        return {
            "incident_id": str(incident_id),
            "run": _serialize_investigation_run(run) if run is not None else None,
            "report": _serialize_investigation_report(report) if report is not None else None,
            "findings": [_serialize_investigation_finding(f) for f in findings],
        }

    @read_router.get("/investigations/{run_id}")
    def get_investigation_run(
        run_id: UUID,
        session: Session = Depends(session_dependency),
    ) -> dict[str, Any]:
        try:
            run, report, findings = investigation_repo.get_run_with_report(session, run_id)
        except Exception as exc:
            logger.exception("investigation run lookup failed", extra={"run_id": str(run_id)})
            raise HTTPException(status_code=503, detail={"message": "Investigation storage unavailable"}) from exc
        if run is None:
            raise HTTPException(status_code=404, detail={"message": "Investigation run not found"})
        return {
            "run": _serialize_investigation_run(run),
            "report": _serialize_investigation_report(report) if report is not None else None,
            "findings": [_serialize_investigation_finding(f) for f in findings],
        }

    app.include_router(ingest_router)
    app.include_router(read_router)
    return app
