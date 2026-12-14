"""Startup shared by the consumer processes: settings, topics, consumer, dead-letter queue, clean shutdown."""

import logging
import threading
from collections.abc import Callable

from app.env import load_env
from app.streaming.config import KafkaSettings, kafka_settings
from app.streaming.consumer import PartitionedProcessor

logger = logging.getLogger(__name__)


def configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def require_database() -> bool:
    from app.db import session as db_session

    db_session.init_db()
    if db_session.SessionLocal is None:
        logger.error("Set DATABASE_URL: this consumer writes to Postgres.")
        return False
    return True


def run_consumer_process[T](
    *,
    role: str,
    group_id: str,
    topic: Callable[[KafkaSettings], str],
    decode: Callable[[bytes | None], T],
    build_handler: Callable[[KafkaSettings], Callable[[list[T]], None] | PartitionedProcessor[T]],
    needs_database: bool = True,
) -> int:
    from confluent_kafka import Consumer, Producer
    from confluent_kafka.admin import AdminClient

    from app.streaming.consumer import DeadLetterQueue, consumer_config, run_consumer, stop_on_signals
    from app.streaming.producer import producer_config
    from app.streaming.topics import ensure_topics, topic_specs

    configure_logging()
    load_env()
    settings = kafka_settings()
    if settings is None:
        logger.error("Set KAFKA_BOOTSTRAP_SERVERS to run the %s consumer.", role)
        return 2
    if needs_database and not require_database():
        return 2

    ensure_topics(AdminClient({"bootstrap.servers": settings.bootstrap_servers}), topic_specs(settings))
    consumer = Consumer(consumer_config(settings, group_id, role=role))
    dlq = DeadLetterQueue(Producer(producer_config(settings, role=f"{role}-dlq")), settings.dead_letter_topic)
    stop = threading.Event()
    stop_on_signals(stop)

    logger.info("Consumer group %s reading %s", group_id, topic(settings))
    stats = run_consumer(consumer, [topic(settings)], decode, build_handler(settings), dlq, stop=stop)
    logger.info(
        "Stopped after %d batches: %d processed, %d dead-lettered", stats.batches, stats.processed, stats.dead_lettered
    )
    return 0
