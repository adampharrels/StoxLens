"""Publish events to Kafka.

Producer settings, and why:
- acks=all: the broker confirms a write only after every in-sync replica has it, so a confirmed message
  survives a broker failure.
- enable.idempotence: the producer numbers each message, and the broker drops duplicates created when the
  producer retries after a lost acknowledgement. Retries can then never write the same message twice or
  out of order within a partition.
- linger.ms and compression: wait a few milliseconds to batch messages, then compress the batch. Minute
  bars arrive in bursts at the top of each minute, so batching cuts requests with no visible delay.

Sending is asynchronous: produce() only queues a message. The broker's answer arrives later through the
delivery callback, which poll() and flush() run.
"""

import logging
from collections.abc import Callable
from typing import Any, Protocol

from app.streaming.config import KafkaSettings
from app.streaming.events import AlertEvent, BarEvent, EncodedMessage, encode_alert, encode_bar

logger = logging.getLogger(__name__)


class ProducerLike(Protocol):
    def produce(self, *args: Any, **kwargs: Any) -> None: ...

    def poll(self, timeout: float = ...) -> int: ...

    def flush(self, timeout: float = ...) -> int: ...


def producer_config(settings: KafkaSettings, role: str = "ingestor") -> dict[str, str | int | bool]:
    return {
        "bootstrap.servers": settings.bootstrap_servers,
        "client.id": f"{settings.client_id}-{role}",
        "acks": "all",
        "enable.idempotence": True,
        "linger.ms": 20,
        "compression.type": "lz4",
        # Give up on a message after two minutes of retries; the delivery callback then reports it as failed.
        "delivery.timeout.ms": 120_000,
    }


class TopicPublisher[T]:
    def __init__(self, producer: ProducerLike, topic: str, encode: Callable[[T], EncodedMessage]) -> None:
        self._producer = producer
        self._topic = topic
        self._encode = encode
        self.delivered = 0
        self.failed = 0

    def publish(self, item: T) -> None:
        key, value, headers = self._encode(item)
        self.send(key, value, headers)

    def send(self, key: bytes | None, value: bytes | None, headers: list[tuple[str, bytes]]) -> None:
        def produce() -> None:
            self._producer.produce(self._topic, key=key, value=value, headers=headers, on_delivery=self._on_delivery)

        try:
            produce()
        except BufferError:
            # The local send queue is full: serve delivery callbacks to free space, then try once more.
            self._producer.poll(1)
            produce()
        # Serve delivery callbacks for earlier messages without blocking.
        self._producer.poll(0)

    def flush(self, timeout_seconds: float = 10) -> int:
        """Wait for outstanding deliveries; return how many are still unconfirmed."""
        return self._producer.flush(timeout_seconds)

    def _on_delivery(self, error: Any, message: Any) -> None:
        if error is not None:
            self.failed += 1
            logger.error("Delivery to %s failed: %s", self._topic, error)
            return
        self.delivered += 1


class BarPublisher(TopicPublisher[BarEvent]):
    def __init__(self, producer: ProducerLike, topic: str) -> None:
        super().__init__(producer, topic, encode_bar)


class AlertPublisher(TopicPublisher[AlertEvent]):
    def __init__(self, producer: ProducerLike, topic: str) -> None:
        super().__init__(producer, topic, encode_alert)
