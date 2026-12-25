"""Static allowlist registry for read-only evidence collectors."""

from collections.abc import Iterable

from sentinelops.evidence.contracts import CollectionContext, EvidenceCollector


class CollectorRegistry:
    """Explicit collector registry; never dynamically imports or reflects cloud data."""

    def __init__(self, enabled_collector_ids: Iterable[str] | None = None) -> None:
        self._collectors: dict[str, EvidenceCollector] = {}
        self._enabled: frozenset[str] | None = (
            None if enabled_collector_ids is None else frozenset(enabled_collector_ids)
        )

    def register(self, collector: EvidenceCollector) -> None:
        if not collector.collector_id or not collector.collector_id.strip():
            raise ValueError("collector_id must be non-empty")
        if collector.collector_id in self._collectors:
            raise ValueError(f"collector already registered: {collector.collector_id}")
        self._collectors[collector.collector_id] = collector

    def get(self, collector_id: str) -> EvidenceCollector | None:
        return self._collectors.get(collector_id)

    def list_registered(self) -> list[str]:
        return sorted(self._collectors.keys())

    def select(self, context: CollectionContext) -> list[EvidenceCollector]:
        selected: list[EvidenceCollector] = []
        for collector_id in sorted(self._collectors):
            if self._enabled is not None and collector_id not in self._enabled:
                continue
            collector = self._collectors[collector_id]
            if collector.supports(context):
                selected.append(collector)
        return selected
