"""Orchestrates bounded, idempotent, read-only evidence collection outside DB locks."""

import logging
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from sentinelops.database.models import EventRecord, EvidenceItem, Incident
from sentinelops.evidence.contracts import (
    CollectedEvidenceDraft,
    CollectionContext,
    CollectionLimits,
    CollectionTimeoutError,
    EvidenceCollector,
    NormalizedEvidenceItem,
    PermanentCollectionError,
    RetryableCollectionError,
    RunStatus,
    canonical_payload_hash,
    evidence_dedupe_key,
    run_idempotency_key,
)
from sentinelops.evidence.registry import CollectorRegistry
from sentinelops.evidence.repository import EvidenceRepository
from sentinelops.evidence.sanitizer import sanitize_payload, sanitize_text
from sentinelops.evidence.settings import EvidenceSettings

logger = logging.getLogger("sentinelops.evidence")


@dataclass(frozen=True)
class CollectionOutcome:
    run_id: UUID | None
    run_status: RunStatus
    incident_status: str | None
    should_retry: bool
    error_summary: str | None = None


def _run_with_timeout(
    collector: EvidenceCollector,
    context: CollectionContext,
    limits: CollectionLimits,
    timeout_seconds: float,
) -> list[CollectedEvidenceDraft]:
    executor = ThreadPoolExecutor(max_workers=1)
    future = executor.submit(collector.collect, context, limits)
    try:
        return future.result(timeout=max(0.1, timeout_seconds))
    except FutureTimeoutError as exc:
        future.cancel()
        executor.shutdown(wait=False, cancel_futures=True)
        raise CollectionTimeoutError(f"{collector.collector_id} exceeded {timeout_seconds:.1f}s timeout") from exc
    except Exception:
        executor.shutdown(wait=False, cancel_futures=True)
        raise
    else:
        executor.shutdown(wait=True)


def _failure_item(
    *,
    context: CollectionContext,
    collector: EvidenceCollector,
    status: str,
    error_code: str,
    error_message: str,
) -> NormalizedEvidenceItem:
    safe_msg, _ = sanitize_text(error_message, 1024)
    dedupe = evidence_dedupe_key(
        incident_id=context.incident_id,
        event_record_id=context.event_record_id,
        collector_id=collector.collector_id,
        collector_version=collector.version,
        resource_ref=context.resource_ref,
        observation_start=context.window_start,
        observation_end=context.window_end,
    )
    payload: dict = {"error_code": error_code[:64]}
    return NormalizedEvidenceItem(
        incident_id=context.incident_id,
        run_id=context.run_id,
        dedupe_key=dedupe,
        evidence_type=collector.evidence_type,
        provider=collector.provider,
        collector_id=collector.collector_id,
        collector_version=collector.version,
        resource_ref=context.resource_ref,
        collected_at=datetime.now(timezone.utc),
        observation_start=context.window_start,
        observation_end=context.window_end,
        status=status,  # type: ignore[arg-type]
        payload=payload,
        payload_hash=canonical_payload_hash(payload),
        truncated=False,
        error_code=error_code[:64],
        error_message=safe_msg,
        provenance={
            "account_id": context.account_id,
            "region": context.region,
            "collector_id": collector.collector_id,
            "schema_version": 1,
        },
    )


class EvidenceCollectionService:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        registry: CollectorRegistry,
        settings: EvidenceSettings,
        repository: EvidenceRepository | None = None,
    ) -> None:
        self.sessions = sessions
        self.registry = registry
        self.settings = settings
        self.repository = repository or EvidenceRepository()

    def collect_for_event(
        self,
        *,
        dedupe_key: str,
        event_id: str,
        correlation_id: str,
        can_retry: bool,
    ) -> CollectionOutcome:
        # DB TX 1: Load incident/event, claim or resume run, and release locks before AWS calls.
        with self.sessions.begin() as session:
            record = session.scalar(
                select(EventRecord).where(EventRecord.dedupe_key == dedupe_key)
            )
            if record is None:
                raise PermanentCollectionError("EVENT_NOT_FOUND", "event record does not exist")
            incident = session.get(Incident, record.incident_id)
            if incident is None:
                raise PermanentCollectionError("INCIDENT_NOT_FOUND", "incident does not exist")

            window_start = record.event_timestamp - timedelta(minutes=self.settings.lookback_minutes)
            window_end = record.event_timestamp + timedelta(minutes=self.settings.lookahead_minutes)
            probe_ctx = CollectionContext(
                incident_id=incident.id,
                run_id=incident.id,  # placeholder for support matching
                event_record_id=record.id,
                event_id=event_id,
                event_source=record.event_source,
                account_id=incident.account_id,
                region=incident.region,
                alarm_name=incident.alarm_name,
                resource_ref=incident.resource_ref,
                occurred_at=record.event_timestamp,
                window_start=window_start,
                window_end=window_end,
                correlation_id=correlation_id,
            )
            selected = self.registry.select(probe_ctx)
            run_key = run_idempotency_key(
                incident_id=incident.id,
                event_record_id=record.id,
                collector_ids=[c.collector_id for c in selected],
                lookback_minutes=self.settings.lookback_minutes,
                lookahead_minutes=self.settings.lookahead_minutes,
            )
            claim = self.repository.claim_run(
                session,
                incident_id=incident.id,
                event_record_id=record.id,
                idempotency_key=run_key,
                requested_collectors=len(selected),
            )
            if claim.already_terminal:
                return CollectionOutcome(
                    run_id=claim.run_id,
                    run_status=claim.status,  # type: ignore[arg-type]
                    incident_status=incident.status,
                    should_retry=False,
                )

            cached_metric: dict | None = None
            if "aws.cloudwatch.alarm_metadata" in claim.completed_collector_ids:
                meta_row = session.scalar(
                    select(EvidenceItem).where(
                        EvidenceItem.run_id == claim.run_id,
                        EvidenceItem.collector_id == "aws.cloudwatch.alarm_metadata",
                        EvidenceItem.status == "collected",
                    )
                )
                if meta_row is not None and isinstance(meta_row.payload_json.get("metric"), dict):
                    cached_metric = meta_row.payload_json["metric"]

            context = probe_ctx.model_copy(
                update={
                    "run_id": claim.run_id,
                    "shared_data": {"alarm_metric": cached_metric} if cached_metric else {},
                }
            )
            incident_id = incident.id
            event_record_id = record.id

        # No DB transaction held during external collection.
        if not selected:
            with self.sessions.begin() as session:
                self.repository.finalize_run(
                    session,
                    run_id=claim.run_id,
                    incident_id=incident_id,
                    event_record_id=event_record_id,
                    run_status="unsupported",
                    incident_status="evidence_unsupported",
                    event_processing_status="unsupported",
                    succeeded_collectors=0,
                    failed_collectors=0,
                    error_summary="No collectors support this event source or resource",
                    items=[],
                )
            return CollectionOutcome(
                run_id=claim.run_id,
                run_status="unsupported",
                incident_status="evidence_unsupported",
                should_retry=False,
            )

        # Ensure alarm_metadata runs before metric_observations when both are selected.
        ordered = sorted(
            selected,
            key=lambda c: (0 if c.collector_id == "aws.cloudwatch.alarm_metadata" else 1, c.collector_id),
        )
        deadline = time.monotonic() + self.settings.total_timeout_seconds
        limits = self.settings.limits
        items: list[NormalizedEvidenceItem] = []
        succeeded_count = len(claim.completed_collector_ids)
        failed_count = 0
        has_retryable_failure = False
        errors: list[str] = []

        for collector in ordered:
            if collector.collector_id in claim.completed_collector_ids:
                continue

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                failed_count += 1
                has_retryable_failure = True
                errors.append(f"{collector.collector_id}:TIMEOUT")
                items.append(
                    _failure_item(
                        context=context,
                        collector=collector,
                        status="timeout",
                        error_code="TIMEOUT",
                        error_message="Total collection deadline exceeded",
                    )
                )
                continue

            per_call_timeout = min(limits.timeout_seconds, remaining)
            try:
                drafts = _run_with_timeout(collector, context, limits, per_call_timeout)
            except CollectionTimeoutError as exc:
                failed_count += 1
                has_retryable_failure = True
                errors.append(f"{collector.collector_id}:{exc.code}")
                logger.warning(
                    "evidence collector timed out",
                    extra={"incident_id": str(incident_id), "collector_id": collector.collector_id},
                )
                items.append(
                    _failure_item(
                        context=context,
                        collector=collector,
                        status="timeout",
                        error_code=exc.code,
                        error_message=str(exc),
                    )
                )
            except RetryableCollectionError as exc:
                failed_count += 1
                has_retryable_failure = True
                errors.append(f"{collector.collector_id}:{exc.code}")
                logger.warning(
                    "evidence collector retryable failure",
                    extra={
                        "incident_id": str(incident_id),
                        "collector_id": collector.collector_id,
                        "error_code": exc.code,
                    },
                )
                items.append(
                    _failure_item(
                        context=context,
                        collector=collector,
                        status="failed",
                        error_code=exc.code,
                        error_message=str(exc),
                    )
                )
            except PermanentCollectionError as exc:
                failed_count += 1
                errors.append(f"{collector.collector_id}:{exc.code}")
                logger.warning(
                    "evidence collector permanent failure",
                    extra={
                        "incident_id": str(incident_id),
                        "collector_id": collector.collector_id,
                        "error_code": exc.code,
                    },
                )
                items.append(
                    _failure_item(
                        context=context,
                        collector=collector,
                        status="failed",
                        error_code=exc.code,
                        error_message=str(exc),
                    )
                )
            except Exception as exc:
                failed_count += 1
                has_retryable_failure = True
                code = type(exc).__name__[:64]
                errors.append(f"{collector.collector_id}:{code}")
                logger.exception(
                    "evidence collector unexpected error",
                    extra={"incident_id": str(incident_id), "collector_id": collector.collector_id},
                )
                items.append(
                    _failure_item(
                        context=context,
                        collector=collector,
                        status="failed",
                        error_code="UNEXPECTED_ERROR",
                        error_message=f"Unexpected collector failure ({code})",
                    )
                )
            else:
                succeeded_count += 1
                for draft in drafts:
                    clean_payload, trunc = sanitize_payload(draft.payload, limits)
                    dedupe = evidence_dedupe_key(
                        incident_id=incident_id,
                        event_record_id=event_record_id,
                        collector_id=draft.collector_id,
                        collector_version=draft.collector_version,
                        resource_ref=draft.resource_ref,
                        observation_start=draft.observation_start,
                        observation_end=draft.observation_end,
                    )
                    items.append(
                        NormalizedEvidenceItem(
                            incident_id=incident_id,
                            run_id=claim.run_id,
                            dedupe_key=dedupe,
                            evidence_type=draft.evidence_type,
                            provider=draft.provider,
                            collector_id=draft.collector_id,
                            collector_version=draft.collector_version,
                            resource_ref=draft.resource_ref,
                            collected_at=datetime.now(timezone.utc),
                            observation_start=draft.observation_start,
                            observation_end=draft.observation_end,
                            status=draft.status,
                            payload=clean_payload,
                            payload_hash=canonical_payload_hash(clean_payload),
                            truncated=draft.truncated or trunc,
                            error_code=draft.error_code,
                            error_message=draft.error_message,
                            provenance=draft.provenance,
                        )
                    )
                    if (
                        collector.collector_id == "aws.cloudwatch.alarm_metadata"
                        and draft.status == "collected"
                        and isinstance(clean_payload.get("metric"), dict)
                    ):
                        context = context.model_copy(
                            update={"shared_data": {"alarm_metric": clean_payload["metric"]}}
                        )

        error_summary = "; ".join(errors)[:1024] if errors else None
        should_retry = False

        if failed_count == 0:
            run_status: RunStatus = "complete"
            incident_status: str | None = "evidence_ready"
            event_status = "processed"
        elif succeeded_count > 0:
            if has_retryable_failure and can_retry:
                run_status = "partial"
                incident_status = None
                event_status = "accepted"
                should_retry = True
            else:
                run_status = "partial"
                incident_status = "evidence_partial"
                event_status = "evidence_partial"
        else:
            if has_retryable_failure and can_retry:
                run_status = "failed"
                incident_status = None
                event_status = "accepted"
                should_retry = True
            else:
                run_status = "failed"
                incident_status = "evidence_failed"
                event_status = "evidence_failed"

        # DB TX 2: Persist items, run status, incident status, event status, and AuditEvent atomically.
        with self.sessions.begin() as session:
            self.repository.finalize_run(
                session,
                run_id=claim.run_id,
                incident_id=incident_id,
                event_record_id=event_record_id,
                run_status=run_status,
                incident_status=incident_status,
                event_processing_status=event_status,
                succeeded_collectors=succeeded_count,
                failed_collectors=failed_count,
                error_summary=error_summary,
                items=items,
            )

        return CollectionOutcome(
            run_id=claim.run_id,
            run_status=run_status,
            incident_status=incident_status,
            should_retry=should_retry,
            error_summary=error_summary,
        )
