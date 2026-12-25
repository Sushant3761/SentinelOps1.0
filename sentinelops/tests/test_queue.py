import json
from uuid import uuid4

from sentinelops.queue.sqs import SQSQueue
from sentinelops.queue.settings import QueueConfigurationError, QueueSettings


class FakeSQS:
    def __init__(self):
        self.calls = []

    def send_message(self, **kwargs):
        self.calls.append(("send", kwargs))

    def receive_message(self, **kwargs):
        self.calls.append(("receive", kwargs))
        return {"Messages": [{"Body": "{}", "ReceiptHandle": "r", "MessageAttributes": {"sentinelops_id": {"StringValue": str(uuid4())}}, "Attributes": {"ApproximateReceiveCount": "2"}}]}

    def delete_message(self, **kwargs):
        self.calls.append(("delete", kwargs))

    def change_message_visibility(self, **kwargs):
        self.calls.append(("visibility", kwargs))


def test_sqs_publish_receive_ack_retry_and_dlq():
    client = FakeSQS()
    queue = SQSQueue("queue", dlq_url="dlq", region="local", client=client)
    msg_id = uuid4()
    queue.publish(msg_id, json.dumps({"event": {}}))
    message = queue.receive(wait_seconds=99)
    receive_call = next(
    call[1] for call in client.calls if call[0] == "receive"
)

    assert receive_call["MessageAttributeNames"] == ["sentinelops_id"]
    assert receive_call["AttributeNames"] == ["ApproximateReceiveCount"]
    assert receive_call["WaitTimeSeconds"] == 20

    assert message and message.attempts == 2
    queue.retry(message, "transient")
    assert client.calls[-1][0] == "visibility"
    queue.acknowledge(message)
    assert client.calls[-1][0] == "delete"
    queue.dead_letter(message, "bad")
    assert [call[0] for call in client.calls].count("send") == 2
    assert client.calls[-2][1]["QueueUrl"] == "dlq"


def test_sqs_backend_requires_queue_and_dlq():
    import pytest
    with pytest.raises(QueueConfigurationError):
        QueueSettings.from_env({"SENTINELOPS_QUEUE_BACKEND": "sqs", "SENTINELOPS_SQS_QUEUE_URL": "q"})


def test_invalid_queue_settings_are_rejected():
    import pytest
    with pytest.raises(QueueConfigurationError):
        QueueSettings.from_env({"SENTINELOPS_MAX_ATTEMPTS": "0"})
    with pytest.raises(QueueConfigurationError):
        QueueSettings.from_env({"SENTINELOPS_BATCH_SIZE": "-1"})


def test_sqs_receive_rejects_missing_sentinelops_id():
    import pytest

    class MissingIdSQS(FakeSQS):
        def receive_message(self, **kwargs):
            return {
                "Messages": [{
                    "Body": "{}",
                    "ReceiptHandle": "r",
                    "Attributes": {"ApproximateReceiveCount": "1"},
                }]
            }

    queue = SQSQueue(
        "queue", dlq_url="dlq", region="local", client=MissingIdSQS()
    )

    with pytest.raises(ValueError, match="sentinelops_id"):
        queue.receive()


def test_sqs_receive_rejects_invalid_sentinelops_id():
    import pytest

    class InvalidIdSQS(FakeSQS):
        def receive_message(self, **kwargs):
            return {
                "Messages": [{
                    "Body": "{}",
                    "ReceiptHandle": "r",
                    "MessageAttributes": {
                        "sentinelops_id": {"StringValue": "not-a-valid-uuid"}
                    },
                    "Attributes": {"ApproximateReceiveCount": "1"},
                }]
            }

    queue = SQSQueue(
        "queue", dlq_url="dlq", region="local", client=InvalidIdSQS()
    )

    with pytest.raises(ValueError):
        queue.receive()
