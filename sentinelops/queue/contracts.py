"""Queue message contract and adapter interface."""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID


@dataclass(frozen=True)
class QueueMessage:
    message_id: UUID
    body: str
    receipt: str
    attempts: int


class LeaseLostError(RuntimeError):
    """Raised when a queue lease has expired or ownership has been lost."""


class MessageQueue(Protocol):
    def publish(self, message_id: UUID, body: str) -> None: ...
    def receive(self, wait_seconds: int = 1) -> QueueMessage | None: ...
    def acknowledge(self, message: QueueMessage) -> None: ...
    def retry(self, message: QueueMessage, error: str) -> None: ...
    def dead_letter(self, message: QueueMessage, error: str) -> None: ...
