"""Rewind a consumer group so it re-reads past messages.

Run with, for example:
    python -m app.streaming.replay --group intraday-alerts --since 2026-12-11T14:30:00Z
    python -m app.streaming.replay --group bar-store --from-beginning --dry-run

Kafka keeps messages after they are read, so replay is just moving the group's committed offsets back.
Kafka looks up, for each partition, the first offset at or after the given time (offsets_for_times).
Stop the group's consumers first: Kafka rejects offset changes for a group that has active members.
After the reset, start the consumers again and they re-process from there. Because every StoxLens
consumer is idempotent, replaying never creates duplicate rows or alerts.
"""

import argparse
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Protocol

from confluent_kafka import TopicPartition

from app.env import load_env


class ReplayConsumer(Protocol):
    def list_topics(self, *args: Any, **kwargs: Any) -> Any: ...

    def offsets_for_times(self, *args: Any, **kwargs: Any) -> list[TopicPartition]: ...

    def get_watermark_offsets(self, *args: Any, **kwargs: Any) -> tuple[int, int]: ...


def _partitions(consumer: ReplayConsumer, topic: str, timeout: float) -> list[int]:
    metadata = consumer.list_topics(topic, timeout=timeout)
    topic_metadata = metadata.topics.get(topic)
    if topic_metadata is None or topic_metadata.error is not None or not topic_metadata.partitions:
        raise ValueError(f"Topic {topic} does not exist.")
    return sorted(topic_metadata.partitions)


def replay_offsets(
    consumer: ReplayConsumer, topic: str, *, since: datetime | None, timeout: float = 10
) -> list[TopicPartition]:
    """Offsets to commit so the group restarts at `since` (or at the oldest retained message if None)."""
    partitions = _partitions(consumer, topic, timeout)
    if since is None:
        return [
            TopicPartition(topic, partition, consumer.get_watermark_offsets(TopicPartition(topic, partition), timeout=timeout)[0])
            for partition in partitions
        ]

    # Read each partition's end before the lookup: a message arriving in between must not be skipped.
    ends = {
        partition: consumer.get_watermark_offsets(TopicPartition(topic, partition), timeout=timeout)[1]
        for partition in partitions
    }
    since_ms = int(since.timestamp() * 1000)
    found = consumer.offsets_for_times([TopicPartition(topic, partition, since_ms) for partition in partitions], timeout=timeout)
    offsets: list[TopicPartition] = []
    for item in found:
        # No message at or after `since` in this partition: start at its end as it was, i.e. only new messages.
        offset = item.offset if item.offset >= 0 else ends[item.partition]
        offsets.append(TopicPartition(topic, item.partition, offset))
    return offsets


def _parse_since(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def main(argv: Sequence[str] | None = None) -> int:
    from confluent_kafka import Consumer, KafkaException

    from app.streaming.config import kafka_settings

    parser = argparse.ArgumentParser(description="Rewind a Kafka consumer group to re-process past messages.")
    parser.add_argument("--group", required=True, help="Consumer group to rewind, e.g. intraday-alerts")
    parser.add_argument("--topic", help="Topic to rewind (defaults to the bars topic)")
    when = parser.add_mutually_exclusive_group(required=True)
    when.add_argument("--since", type=_parse_since, help="ISO time to restart from, e.g. 2026-12-11T14:30:00Z")
    when.add_argument("--from-beginning", action="store_true", help="Restart from the oldest retained message")
    parser.add_argument("--dry-run", action="store_true", help="Show the new offsets without committing them")
    args = parser.parse_args(argv)

    load_env()
    settings = kafka_settings()
    if settings is None:
        print("Set KAFKA_BOOTSTRAP_SERVERS first.", file=sys.stderr)
        return 2
    topic = args.topic or settings.bars_topic
    consumer = Consumer(
        {"bootstrap.servers": settings.bootstrap_servers, "group.id": args.group, "enable.auto.commit": False}
    )
    try:
        offsets = replay_offsets(consumer, topic, since=None if args.from_beginning else args.since)
        for item in offsets:
            print(f"{topic} partition {item.partition}: restart at offset {item.offset}")
        if args.dry_run:
            print("Dry run: nothing committed.")
            return 0
        try:
            consumer.commit(offsets=offsets, asynchronous=False)
        except KafkaException as exc:
            print(f"Could not move offsets ({exc}). Stop every consumer in group {args.group} and retry.", file=sys.stderr)
            return 1
        print(f"Group {args.group} will re-read {topic} from these offsets when it next starts.")
        return 0
    finally:
        consumer.close()


if __name__ == "__main__":
    raise SystemExit(main())
