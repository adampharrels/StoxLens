"""Create the topics StoxLens needs. Safe to run repeatedly: existing topics are left alone.

The broker runs with auto topic creation disabled, so a typo in a topic name fails loudly instead of
silently creating a new, empty topic.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from confluent_kafka import KafkaError, KafkaException
from confluent_kafka.admin import NewTopic

from app.streaming.config import KafkaSettings

SEVEN_DAYS_MS = 7 * 24 * 60 * 60 * 1000
THIRTY_DAYS_MS = 30 * 24 * 60 * 60 * 1000


@dataclass(frozen=True)
class TopicSpec:
    name: str
    partitions: int
    config: dict[str, str] = field(default_factory=dict)


class AdminLike(Protocol):
    def create_topics(self, new_topics: list[NewTopic], **kwargs: Any) -> Mapping[str, Any]: ...


def topic_specs(settings: KafkaSettings) -> list[TopicSpec]:
    return [
        # A week of minute bars is enough to replay recent sessions into a new or fixed consumer.
        TopicSpec(settings.bars_topic, settings.bars_partitions, {"cleanup.policy": "delete", "retention.ms": str(SEVEN_DAYS_MS)}),
        # Alerts use the same ticker keys and partition count, so a ticker's alerts stay in order too.
        TopicSpec(settings.alerts_topic, settings.bars_partitions, {"cleanup.policy": "delete", "retention.ms": str(THIRTY_DAYS_MS)}),
        # Dead letters are rare and read by people, not services: one partition, kept for a month.
        TopicSpec(settings.dead_letter_topic, 1, {"cleanup.policy": "delete", "retention.ms": str(THIRTY_DAYS_MS)}),
        # Compacted, not deleted by age: Kafka keeps the latest message for each key forever, so the current
        # watchlist is always there for a reader that starts from the beginning.
        TopicSpec(settings.watchlist_topic, 1, {"cleanup.policy": "compact"}),
    ]


def ensure_topics(
    admin: AdminLike, specs: Sequence[TopicSpec], *, replication_factor: int = 1, timeout_seconds: float = 30
) -> list[str]:
    """Create any missing topics and return the names that were created."""
    new_topics = [
        NewTopic(spec.name, num_partitions=spec.partitions, replication_factor=replication_factor, config=spec.config)
        for spec in specs
    ]
    futures = admin.create_topics(new_topics, request_timeout=timeout_seconds)
    created: list[str] = []
    for name, future in futures.items():
        try:
            future.result()
        except KafkaException as exc:
            error = exc.args[0] if exc.args else None
            if isinstance(error, KafkaError) and error.code() == KafkaError.TOPIC_ALREADY_EXISTS:
                continue
            raise
        created.append(name)
    return created
