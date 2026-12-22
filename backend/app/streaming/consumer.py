"""The consumer loop shared by every StoxLens consumer: at-least-once processing with a dead-letter topic.

Each pass reads a batch, decodes it, hands the good messages to the handler, and only then commits the
offsets. If the process dies anywhere before the commit, Kafka redelivers the whole batch to whoever owns
the partitions next. Nothing is lost; some messages may be processed twice, so every handler must be
idempotent (StoxLens upserts on natural keys).

Two kinds of failure are handled differently:
- A message that can never be processed (bad JSON, unknown schema) is a poison message. Retrying would
  block the partition forever, so it goes to the dead-letter topic and the consumer moves on.
- A failure that may pass (database down) raises out of the loop without committing. The process exits,
  restarts, and retries the same batch.

Handlers come in two kinds. Most are stateless: they get a list of decoded messages. A stateful handler keeps
memory per partition (see PartitionedProcessor) and is told when the group moves partitions to or from it.
"""

import logging
import signal
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from confluent_kafka import KafkaError, KafkaException, TopicPartition

from app.streaming.config import KafkaSettings
from app.streaming.events import DECODE_ERRORS
from app.streaming.producer import ProducerLike

logger = logging.getLogger(__name__)

POISON_ERRORS = DECODE_ERRORS
# Commit failures caused by a rebalance: the partitions moved, and their new owner will redeliver the batch.
REBALANCE_ERROR_CODES = {
    KafkaError.REBALANCE_IN_PROGRESS,
    KafkaError.ILLEGAL_GENERATION,
    KafkaError.UNKNOWN_MEMBER_ID,
    KafkaError._STATE,
}


class ConsumerLike(Protocol):
    def subscribe(self, *args: Any, **kwargs: Any) -> None: ...

    def consume(self, *args: Any, **kwargs: Any) -> list[Any]: ...

    def commit(self, *args: Any, **kwargs: Any) -> Any: ...

    def close(self) -> None: ...


def consumer_config(settings: KafkaSettings, group_id: str, *, role: str) -> dict[str, str | int | bool]:
    return {
        "bootstrap.servers": settings.bootstrap_servers,
        "group.id": group_id,
        "client.id": f"{settings.client_id}-{role}",
        # Offsets are committed by hand after processing; auto-commit could mark a message done before it is.
        "enable.auto.commit": False,
        # A brand-new group starts from the oldest retained message, so it sees the whole retained history.
        "auto.offset.reset": "earliest",
        # When consumers join or leave, move only the partitions that must move instead of pausing them all.
        "partition.assignment.strategy": "cooperative-sticky",
    }


class DeadLetterQueue:
    """Copies poison messages to the dead-letter topic with headers saying where they came from and why."""

    def __init__(self, producer: ProducerLike, topic: str) -> None:
        self._producer = producer
        self._topic = topic
        self.sent = 0
        self._failed = 0

    def send(self, message: Any, reason: str) -> None:
        headers = list(message.headers() or [])
        headers += [
            ("dlq-reason", reason[:500].encode()),
            ("dlq-source", f"{message.topic()}/{message.partition()}/{message.offset()}".encode()),
        ]
        self._producer.produce(
            self._topic, key=message.key(), value=message.value(), headers=headers, on_delivery=self._on_delivery
        )
        self._producer.poll(0)
        self.sent += 1

    def confirm(self, timeout_seconds: float = 30) -> bool:
        """Wait for the dead-letter writes sent since the last call; True only if every one was stored.

        An empty send queue is not enough: a write that failed (e.g. timed out) also leaves the queue, and
        only the delivery callback reports the failure.
        """
        pending = self._producer.flush(timeout_seconds)
        failed, self._failed = self._failed, 0
        return pending == 0 and failed == 0

    def _on_delivery(self, error: Any, message: Any) -> None:
        if error is not None:
            self._failed += 1
            logger.error("Dead-letter write to %s failed: %s", self._topic, error)


@dataclass(frozen=True)
class Record[T]:
    """A decoded message and the partition it was read from."""

    partition: int
    value: T


@runtime_checkable
class PartitionedProcessor[T](Protocol):
    """A handler that keeps state per partition, so its state has to follow the partitions it owns.

    When a consumer joins or leaves the group, Kafka moves partitions between the members (a rebalance). A
    stateless handler does not notice. A stateful one must build state for each partition it gains, from
    the messages before the group's committed offset, and drop the state of each partition it loses: if the
    partition comes back later, that memory stopped updating while another member owned it.

    Partition numbers are those of the one topic the processor reads. on_assign runs before the first
    message of a new partition is handed over; on_revoke runs after the last batch from a lost partition was
    handled (and committed, unless the commit failed, in which case the next owner gets the batch again).
    """

    def process(self, records: list[Record[T]]) -> None: ...

    def on_assign(self, partitions: list[int]) -> None: ...

    def on_revoke(self, partitions: list[int]) -> None: ...


@dataclass
class BatchResult[T]:
    records: list[Record[T]]
    dead_lettered: int


def decode_batch[T](messages: Sequence[Any], decode: Callable[[bytes | None], T], dlq: DeadLetterQueue) -> BatchResult[T]:
    records: list[Record[T]] = []
    dead_lettered = 0
    for message in messages:
        error = message.error()
        if error is not None:
            if error.fatal():
                raise KafkaException(error)
            logger.warning("Consumer error: %s", error)
            continue
        try:
            records.append(Record(message.partition(), decode(message.value())))
        except POISON_ERRORS as exc:
            logger.warning(
                "Dead-lettering %s/%s/%s: %s", message.topic(), message.partition(), message.offset(), exc
            )
            dlq.send(message, f"{type(exc).__name__}: {exc}")
            dead_lettered += 1
    return BatchResult(records, dead_lettered)


@dataclass
class ConsumerStats:
    batches: int = 0
    processed: int = 0
    dead_lettered: int = 0


def run_consumer[T](
    consumer: ConsumerLike,
    topics: list[str],
    decode: Callable[[bytes | None], T],
    handler: Callable[[list[T]], None] | PartitionedProcessor[T],
    dlq: DeadLetterQueue,
    *,
    stop: threading.Event,
    batch_size: int = 500,
    poll_timeout_seconds: float = 1.0,
) -> ConsumerStats:
    stats = ConsumerStats()
    process = _subscribe(consumer, topics, handler)
    try:
        while not stop.is_set():
            messages = consumer.consume(num_messages=batch_size, timeout=poll_timeout_seconds)
            if not messages:
                continue
            batch = decode_batch(messages, decode, dlq)
            if batch.records:
                process(batch.records)
            # A poison message may only be skipped once its dead-letter copy is safely stored.
            if batch.dead_lettered and not dlq.confirm():
                raise RuntimeError("Dead-letter writes were not confirmed; not committing this batch.")
            commit_offsets(consumer)
            stats.batches += 1
            stats.processed += len(batch.records)
            stats.dead_lettered += batch.dead_lettered
    finally:
        consumer.close()
    return stats


def _subscribe[T](
    consumer: ConsumerLike, topics: list[str], handler: Callable[[list[T]], None] | PartitionedProcessor[T]
) -> Callable[[list[Record[T]]], None]:
    """Subscribe, wiring a stateful handler to the rebalance callbacks; return what processes a batch."""
    if isinstance(handler, PartitionedProcessor):
        processor = handler

        def assigned(_consumer: Any, partitions: list[TopicPartition]) -> None:
            # Returning without calling assign() lets the client finish the assignment itself.
            processor.on_assign([item.partition for item in partitions])

        def revoked(_consumer: Any, partitions: list[TopicPartition]) -> None:
            processor.on_revoke([item.partition for item in partitions])

        # "Lost" partitions (this member was presumed dead and they were reassigned) are dropped like revoked ones.
        consumer.subscribe(topics, on_assign=assigned, on_revoke=revoked, on_lost=revoked)
        return processor.process

    stateless = handler
    consumer.subscribe(topics)
    return lambda records: stateless([record.value for record in records])


def commit_offsets(consumer: ConsumerLike, offsets: list[TopicPartition] | None = None) -> None:
    """Commit synchronously: the consumed positions, or the given offsets. A commit refused because the group is
    rebalancing is skipped (the next owner of those partitions redelivers from the last commit); others raise."""
    try:
        if offsets is None:
            consumer.commit(asynchronous=False)
        else:
            consumer.commit(offsets=offsets, asynchronous=False)
    except KafkaException as exc:
        error = exc.args[0] if exc.args else None
        if not isinstance(error, KafkaError):
            raise
        if error.code() == KafkaError._NO_OFFSET:
            return  # nothing new to commit, e.g. the batch held only consumer errors
        if error.code() in REBALANCE_ERROR_CODES or error.retriable():
            logger.warning("Commit skipped during a rebalance (the batch will be redelivered): %s", error)
            return
        raise


def stop_on_signals(stop: threading.Event) -> None:
    """Let SIGINT/SIGTERM finish the current batch, commit, and close cleanly."""

    def handler(signum: int, frame: object) -> None:
        logger.info("Stopping after the current batch")
        stop.set()

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)
