"""AWS SQS adapter. boto3 is imported only when this adapter is constructed."""

from uuid import UUID

from sentinelops.queue.contracts import QueueMessage


class SQSQueue:
    def __init__(self, queue_url: str, *, region: str, dlq_url: str, visibility_timeout: int = 60, client=None) -> None:
        if not queue_url or not dlq_url:
            raise ValueError("SQS source and DLQ URLs are required")
        if client is None:
            import boto3

            client = boto3.client("sqs", region_name=region)
        self.client = client
        self.queue_url = queue_url
        self.dlq_url = dlq_url
        self.visibility_timeout = visibility_timeout

    def publish(self, message_id: UUID, body: str) -> None:
        self.client.send_message(QueueUrl=self.queue_url, MessageBody=body,
                                 MessageAttributes={"sentinelops_id": {"DataType": "String", "StringValue": str(message_id)}})

    def receive(self, wait_seconds: int = 10) -> QueueMessage | None:
        response = self.client.receive_message(
            QueueUrl=self.queue_url,
            MaxNumberOfMessages=1,
            WaitTimeSeconds=min(max(wait_seconds, 0), 20),
            VisibilityTimeout=self.visibility_timeout,
            AttributeNames=["ApproximateReceiveCount"],
            MessageAttributeNames=["sentinelops_id"],
        )

        messages = response.get("Messages", [])
        if not messages:
            return None

        msg = messages[0]

        message_attributes = msg.get("MessageAttributes", {})
        sentinelops_attribute = message_attributes.get("sentinelops_id", {})
        message_id = sentinelops_attribute.get("StringValue")

        if not message_id:
            raise ValueError("SQS message is missing a valid sentinelops_id")

        count = int(msg.get("Attributes", {}).get("ApproximateReceiveCount", "1"))

        return QueueMessage(
            UUID(message_id),
            msg["Body"],
            msg["ReceiptHandle"],
            count,
        )

    def acknowledge(self, message: QueueMessage) -> None:
        self.client.delete_message(QueueUrl=self.queue_url, ReceiptHandle=message.receipt)

    def retry(self, message: QueueMessage, error: str) -> None:
        del error  # SQS redrive policy controls receive-count-based retries.
        self.client.change_message_visibility(QueueUrl=self.queue_url, ReceiptHandle=message.receipt,
                                               VisibilityTimeout=0)

    def dead_letter(self, message: QueueMessage, error: str) -> None:
        self.client.send_message(QueueUrl=self.dlq_url, MessageBody=message.body,
                                 MessageAttributes={"failure_reason": {"DataType": "String", "StringValue": error[:256]}})
        self.acknowledge(message)
