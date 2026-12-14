"""Integration tests against a real Kafka broker.

Skipped unless KAFKA_TEST_BOOTSTRAP_SERVERS is set (CI runs a broker as a service container). Each test
creates its own uniquely named topics and consumer groups, so tests never see each other's messages.
"""

import asyncio
import os
import threading
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta

import pytest
from confluent_kafka import Consumer, Producer, TopicPartition
from confluent_kafka.admin import AdminClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import models
from app.db.models import Base
from app.streaming.alerts import IntradayAlertDetector, process_bars, warm_up
from app.streaming.config import KafkaSettings
from app.streaming.consumer import DeadLetterQueue, consumer_config, run_consumer
from app.streaming.events import BarEvent, decode_alert, decode_bar
from app.streaming.gateway import BarHub, gateway_consumer_config
from app.streaming.producer import AlertPublisher, BarPublisher, producer_config
from app.streaming.replay import replay_offsets
from app.streaming.stores import insert_alerts, upsert_bars
from app.streaming.topics import ensure_topics, topic_specs

BOOTSTRAP = os.getenv("KAFKA_TEST_BOOTSTRAP_SERVERS", "")
pytestmark = pytest.mark.skipif(not BOOTSTRAP, reason="Set KAFKA_TEST_BOOTSTRAP_SERVERS to run Kafka integration tests")
START = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)


def _bar(minute: int, *, ticker: str = "MSFT", close: float = 100.0, volume: int = 1_000) -> BarEvent:
    stamp = (START + timedelta(minutes=minute)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return BarEvent(ticker, stamp, close, close, close, close, volume, 10, close, "test")


@pytest.fixture
def settings() -> Iterator[KafkaSettings]:
    suffix = uuid.uuid4().hex[:8]
    settings = KafkaSettings(
        bootstrap_servers=BOOTSTRAP,
        client_id=f"it-{suffix}",
        bars_topic=f"it.bars.{suffix}",
        alerts_topic=f"it.alerts.{suffix}",
        dead_letter_topic=f"it.dlq.{suffix}",
        bars_partitions=3,
    )
    admin = AdminClient({"bootstrap.servers": BOOTSTRAP})
    ensure_topics(admin, topic_specs(settings))
    yield settings
    for future in admin.delete_topics([settings.bars_topic, settings.alerts_topic, settings.dead_letter_topic]).values():
        future.result()


@pytest.fixture
def db() -> Iterator[Session]:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as session:
        yield session


def _publish(settings: KafkaSettings, bars: list[BarEvent]) -> None:
    publisher = BarPublisher(Producer(producer_config(settings)), settings.bars_topic)
    for bar in bars:
        publisher.publish(bar)
    assert publisher.flush(15) == 0
    assert publisher.delivered == len(bars)


def _read_all(settings: KafkaSettings, topic: str, expected: int, timeout: float = 20) -> list:
    """Read a whole topic from the beginning without a consumer group."""
    consumer = Consumer({"bootstrap.servers": BOOTSTRAP, "group.id": f"reader-{uuid.uuid4().hex}", "enable.auto.commit": False})
    partitions = consumer.list_topics(topic, timeout=10).topics[topic].partitions
    consumer.assign([TopicPartition(topic, partition, 0) for partition in partitions])
    messages: list = []
    deadline = datetime.now(UTC) + timedelta(seconds=timeout)
    while len(messages) < expected and datetime.now(UTC) < deadline:
        messages += [message for message in consumer.consume(num_messages=100, timeout=1) if message.error() is None]
    consumer.close()
    return messages


def _consume_group(
    settings: KafkaSettings, group: str, topic: str, decode: Callable, handle: Callable, *, until: int, timeout: float = 30
):
    """Run the real consumer loop until `until` items are handled (or time runs out)."""
    stop = threading.Event()
    seen: list = []

    def handle_and_count(items: list) -> None:
        handle(items)
        seen.extend(items)
        if len(seen) >= until:
            stop.set()

    timer = threading.Timer(timeout, stop.set)
    timer.start()
    try:
        consumer = Consumer(consumer_config(settings, group, role="it"))
        dlq = DeadLetterQueue(Producer(producer_config(settings, role="it-dlq")), settings.dead_letter_topic)
        stats = run_consumer(consumer, [topic], decode, handle_and_count, dlq, stop=stop, batch_size=100)
    finally:
        timer.cancel()
    return stats, seen


def test_bars_for_one_ticker_share_a_partition_and_keep_their_order(settings: KafkaSettings) -> None:
    tickers = ["MSFT", "AAPL", "NVDA", "AMD", "TSLA"]
    _publish(settings, [_bar(minute, ticker=ticker) for minute in range(10) for ticker in tickers])

    messages = _read_all(settings, settings.bars_topic, expected=50)

    assert len(messages) == 50
    for ticker in tickers:
        mine = [message for message in messages if message.key() == ticker.encode()]
        assert len({message.partition() for message in mine}) == 1
        assert [decode_bar(message.value()).timestamp for message in mine] == [_bar(minute).timestamp for minute in range(10)]


def test_a_crash_before_commit_redelivers_the_batch_and_the_store_stays_exact(settings: KafkaSettings, db: Session) -> None:
    _publish(settings, [_bar(minute) for minute in range(5)])
    group = f"{settings.client_id}-bar-store"

    def crash(bars: list[BarEvent]) -> None:
        upsert_bars(db, bars)  # the write succeeds...
        raise RuntimeError("process killed before the offset commit")  # ...then the process dies

    with pytest.raises(RuntimeError):
        _consume_group(settings, group, settings.bars_topic, decode_bar, crash, until=5)

    # The restarted consumer gets the same bars again; the upsert makes the second write harmless.
    _, redelivered = _consume_group(settings, group, settings.bars_topic, decode_bar, lambda bars: upsert_bars(db, bars), until=5)

    assert len(redelivered) == 5
    assert db.scalar(select(func.count()).select_from(models.MinuteBar)) == 5


def test_poison_messages_are_dead_lettered_and_the_group_moves_past_them(settings: KafkaSettings) -> None:
    producer = Producer(producer_config(settings))
    producer.produce(settings.bars_topic, key=b"MSFT", value=b"{not json")
    assert producer.flush(15) == 0
    _publish(settings, [_bar(0)])
    group = f"{settings.client_id}-bar-store"

    stats, handled = _consume_group(settings, group, settings.bars_topic, decode_bar, lambda bars: None, until=1)

    assert len(handled) == 1
    assert stats.dead_lettered == 1
    dead = _read_all(settings, settings.dead_letter_topic, expected=1)
    assert dead[0].value() == b"{not json"
    assert dict(dead[0].headers())["dlq-source"].startswith(settings.bars_topic.encode())
    committed = Consumer({"bootstrap.servers": BOOTSTRAP, "group.id": group}).committed(
        [TopicPartition(settings.bars_topic, partition) for partition in range(3)], timeout=10
    )
    assert sum(max(item.offset, 0) for item in committed) == 2  # past both messages


def test_replay_rewinds_a_group_so_it_reads_history_again(settings: KafkaSettings) -> None:
    _publish(settings, [_bar(minute) for minute in range(6)])
    group = f"{settings.client_id}-alerts"
    _consume_group(settings, group, settings.bars_topic, decode_bar, lambda bars: None, until=6)

    rewinder = Consumer({"bootstrap.servers": BOOTSTRAP, "group.id": group, "enable.auto.commit": False})
    future = replay_offsets(rewinder, settings.bars_topic, since=datetime.now(UTC) + timedelta(hours=1))
    assert all(item.offset >= 0 for item in future)  # nothing newer than that: restart at the end
    rewinder.commit(offsets=replay_offsets(rewinder, settings.bars_topic, since=None), asynchronous=False)
    rewinder.close()

    _, replayed = _consume_group(settings, group, settings.bars_topic, decode_bar, lambda bars: None, until=6)
    assert len(replayed) == 6


def test_bars_flow_through_the_alert_processor_into_the_alert_store(settings: KafkaSettings, db: Session) -> None:
    quiet = [_bar(minute, close=100.0 if minute % 2 == 0 else 100.1) for minute in range(25)]
    _publish(settings, [*quiet, _bar(25, volume=5_000)])
    detector = IntradayAlertDetector()
    publisher = AlertPublisher(Producer(producer_config(settings, role="it-alerts")), settings.alerts_topic)

    def detect(bars: list[BarEvent]) -> None:
        process_bars(detector, publisher, bars)

    _consume_group(settings, f"{settings.client_id}-alerts", settings.bars_topic, decode_bar, detect, until=26)
    _, stored = _consume_group(
        settings, f"{settings.client_id}-alert-store", settings.alerts_topic, decode_alert, lambda items: insert_alerts(db, items), until=1
    )

    assert [alert.code for alert in stored] == ["volume_spike"]
    assert db.scalar(select(models.IntradayAlert.alert_id)) == "MSFT:2026-12-11T15:25:00Z:volume_spike"


def test_a_restarted_alert_processor_rebuilds_its_state_and_still_alerts_on_the_failed_batch(settings: KafkaSettings) -> None:
    quiet = [_bar(minute, close=100.0 if minute % 2 == 0 else 100.1) for minute in range(25)]
    _publish(settings, [*quiet, _bar(25, volume=5_000)])
    partition = _read_all(settings, settings.bars_topic, expected=26)[0].partition()
    group = f"{settings.client_id}-alerts"
    # The previous run committed the 25 quiet bars, then died while publishing the spike's alert.
    committer = Consumer({"bootstrap.servers": BOOTSTRAP, "group.id": group, "enable.auto.commit": False})
    committer.commit(offsets=[TopicPartition(settings.bars_topic, partition, 25)], asynchronous=False)
    committer.close()

    detector = IntradayAlertDetector()  # a fresh process: empty memory
    reader = Consumer(consumer_config(settings, group, role="it-warmup"))
    try:
        assert warm_up(detector, reader, settings.bars_topic) == 25
    finally:
        reader.close()
    publisher = AlertPublisher(Producer(producer_config(settings, role="it-alerts")), settings.alerts_topic)
    _, redelivered = _consume_group(
        settings, group, settings.bars_topic, decode_bar, lambda bars: process_bars(detector, publisher, bars), until=1
    )

    assert [bar.timestamp for bar in redelivered] == [_bar(25).timestamp]
    alerts = _read_all(settings, settings.alerts_topic, expected=1)
    assert [decode_alert(message.value()).code for message in alerts] == ["volume_spike"]


def test_live_chart_gateway_streams_new_bars_to_subscribers(settings: KafkaSettings) -> None:
    async def scenario() -> BarEvent:
        hub = BarHub(lambda: Consumer(gateway_consumer_config(settings)), settings.bars_topic)
        queue = hub.subscribe("MSFT")
        await hub.start()
        try:
            # The gateway starts at the newest offset, so keep publishing until it is listening.
            for attempt in range(40):
                await asyncio.to_thread(_publish, settings, [_bar(attempt)])
                try:
                    return await asyncio.wait_for(queue.get(), timeout=0.5)
                except TimeoutError:
                    continue
            raise AssertionError("The gateway never delivered a bar")
        finally:
            await hub.stop()

    assert asyncio.run(scenario()).ticker == "MSFT"
