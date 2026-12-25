"""Queue publisher boundary and an explicitly local, non-durable adapter."""

from typing import Protocol

from sentinelops.ingestion.schemas import NormalizedOperationalEvent


class EventPublisher(Protocol):
    def publish(self, event: NormalizedOperationalEvent, deduplication_key: str) -> bool:
        """Publish; return False when this adapter already saw the key."""


class InMemoryEventPublisher:
    """Test/local adapter only. State is process-local and is not durable."""

    def __init__(self) -> None:
        self._keys: set[str] = set()
        self.events: list[NormalizedOperationalEvent] = []

    def publish(self, event: NormalizedOperationalEvent, deduplication_key: str) -> bool:
        if deduplication_key in self._keys:
            return False
        self._keys.add(deduplication_key)
        self.events.append(event)
        return True
