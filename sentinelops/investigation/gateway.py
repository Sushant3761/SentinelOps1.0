"""Provider-agnostic model gateway protocol, deterministic fake, and timeout/size guard."""

import json
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from typing import Protocol

from sentinelops.investigation.contracts import (
    ModelRequest,
    ModelResponse,
    PermanentProviderError,
    ProviderTimeoutError,
    ResponseTooLargeError,
    RetryableProviderError,
)


class ModelGateway(Protocol):
    provider_id: str
    model_id: str

    def generate(self, request: ModelRequest) -> ModelResponse: ...


class DeterministicFakeGateway:
    """Offline deterministic gateway for automated tests (never calls any external API)."""

    def __init__(
        self,
        *,
        provider_id: str = "fake",
        model_id: str = "fake-deterministic-v1",
        responses: list[str | Exception] | None = None,
    ) -> None:
        self.provider_id = provider_id
        self.model_id = model_id
        self._responses = list(responses) if responses is not None else None
        self.calls: list[ModelRequest] = []

    def generate(self, request: ModelRequest) -> ModelResponse:
        start = time.monotonic()
        self.calls.append(request)

        if self._responses is not None:
            item = self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
            if isinstance(item, Exception):
                raise item
            elapsed_ms = int((time.monotonic() - start) * 1000)
            return ModelResponse(
                raw_text=item,
                provider_id=self.provider_id,
                model_id=self.model_id,
                latency_ms=elapsed_ms,
                request_id=f"fake-{len(self.calls)}",
            )

        envelope = json.loads(request.untrusted_evidence_json)
        incident = envelope.get("incident", {})
        evidence_items = envelope.get("evidence_items", [])
        usable = [e for e in evidence_items if e.get("status") in {"collected", "empty"}]
        missing = [
            f"{e.get('collector_id', 'unknown')} ({e.get('status', 'failed')})"
            for e in evidence_items
            if e.get("status") not in {"collected", "empty"}
        ]
        completeness = incident.get("evidence_completeness", "missing")

        facts = [
            {
                "statement": f"Evidence item {e['evidence_type']} recorded status '{e['status']}' for {e['resource_ref']}.",
                "evidence_ids": [e["evidence_id"]],
            }
            for e in usable
        ]
        confidence = (
            "medium"
            if completeness == "complete" and usable
            else "low"
            if completeness == "partial" and usable
            else "insufficient_evidence"
        )
        limitations = []
        if completeness != "complete":
            limitations.append(f"Evidence completeness is '{completeness}'.")
        if not usable:
            missing = missing or ["No usable evidence items collected."]

        payload = {
            "schema_version": "1.0",
            "summary": (
                f"Deterministic investigation summary for alarm '{incident.get('alarm_name', 'unknown')}' "
                f"with {len(usable)} usable evidence item(s) (completeness={completeness})."
            ),
            "overall_confidence": confidence,
            "observed_facts": facts,
            "hypotheses": [
                {
                    "statement": "Alarm threshold breach indicates a potential service degradation or configuration change.",
                    "confidence": "low",
                    "supporting_evidence_ids": [e["evidence_id"] for e in usable[:3]],
                    "rationale": "Deterministic baseline hypothesis requiring operator review.",
                }
            ]
            if usable
            else [],
            "contributing_factors": [],
            "impact_assessment": {
                "scope": f"Alarm {incident.get('alarm_name', 'unknown')} in {incident.get('region', 'unknown')}",
                "severity_assessment": incident.get("severity", "unknown") if usable else "unknown",
                "confidence": confidence,
                "evidence_ids": [e["evidence_id"] for e in usable[:3]],
            },
            "diagnostic_next_steps": [
                {
                    "step": "Inspect recent deployments and service error metrics (read-only).",
                    "read_only": True,
                    "rationale": "Confirm whether the alarm correlates with a recent change.",
                }
            ],
            "limitations": limitations,
            "missing_evidence": missing,
        }
        raw = json.dumps(payload, sort_keys=True)
        elapsed_ms = int((time.monotonic() - start) * 1000)
        return ModelResponse(
            raw_text=raw,
            provider_id=self.provider_id,
            model_id=self.model_id,
            latency_ms=elapsed_ms,
            request_id=f"fake-{len(self.calls)}",
        )


def invoke_gateway_safely(gateway: ModelGateway, request: ModelRequest) -> ModelResponse:
    """Call gateway with bounded timeout and response-size enforcement."""
    executor = ThreadPoolExecutor(max_workers=1)
    future = executor.submit(gateway.generate, request)
    try:
        response = future.result(timeout=max(0.1, request.timeout_seconds))
    except FutureTimeoutError as exc:
        future.cancel()
        executor.shutdown(wait=False, cancel_futures=True)
        raise ProviderTimeoutError(
            f"Provider {gateway.provider_id} exceeded {request.timeout_seconds:.1f}s timeout"
        ) from exc
    except (RetryableProviderError, PermanentProviderError, ResponseTooLargeError):
        executor.shutdown(wait=False, cancel_futures=True)
        raise
    except TimeoutError as exc:
        executor.shutdown(wait=False, cancel_futures=True)
        raise ProviderTimeoutError(f"Provider {gateway.provider_id} timed out") from exc
    except ConnectionError as exc:
        executor.shutdown(wait=False, cancel_futures=True)
        raise RetryableProviderError("NETWORK_ERROR", f"Provider {gateway.provider_id} network error") from exc
    except Exception as exc:
        executor.shutdown(wait=False, cancel_futures=True)
        raise RetryableProviderError(
            "PROVIDER_ERROR", f"Provider {gateway.provider_id} failed ({type(exc).__name__})"
        ) from exc
    else:
        executor.shutdown(wait=True)

    encoded_len = len(response.raw_text.encode("utf-8"))
    if encoded_len > request.max_output_bytes:
        raise ResponseTooLargeError(
            f"Model response size {encoded_len} bytes exceeds limit {request.max_output_bytes} bytes"
        )
    return response
