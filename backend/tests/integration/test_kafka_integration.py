"""Integration tests against a real Kafka broker.

Skipped unless KAFKA_TEST_BOOTSTRAP_SERVERS is set (CI runs a broker as a service container). Each test
creates its own uniquely named topics and consumer groups, so tests never see each other's messages.
"""

import asyncio
import os
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta

import pytest
from confluent_kafka import Consumer, KafkaException, Producer, TopicPartition
from confluent_kafka.admin import AdminClient, ConfigResource
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import models
from app.db.models import Base
from app.streaming.alerts import IntradayAlertDetector, build_handler, process_bars
from app.streaming.archiver import ArchiveSettings, S3Archiver
from app.streaming.config import KafkaSettings
from app.streaming.consumer import DeadLetterQueue, PartitionedProcessor, Record, consumer_config, run_consumer
from app.streaming.events import BarEvent, decode_alert, decode_bar
from app.streaming.gateway import BarHub, gateway_consumer_config
from app.streaming.ingestor import run_ingestor
from app.streaming.producer import AlertPublisher, BarPublisher, producer_config
from app.streaming.replay import replay_offsets
from app.streaming.stores import insert_alerts, upsert_bars
from app.streaming.topics import ensure_topics, topic_specs
from app.streaming.watchlist import WatchlistPublisher, follow, read_latest, watchlist_consumer_config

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
        watchlist_topic=f"it.watchlist.{suffix}",
        bars_partitions=3,
    )
    admin = AdminClient({"bootstrap.servers": BOOTSTRAP})
    ensure_topics(admin, topic_specs(settings))
    yield settings
    names = [settings.bars_topic, settings.alerts_topic, settings.dead_letter_topic, settings.watchlist_topic]
    for future in admin.delete_topics(names).values():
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


class _Tracked:
    """Wraps a stateful processor to count what it handles and which partitions it owns (read from other threads)."""

    def __init__(self, inner: PartitionedProcessor, on_record: Callable[[list], None] = lambda values: None) -> None:
        self._inner, self._on_record = inner, on_record
        self._lock = threading.Lock()
        self._owned: set[int] = set()
        self.processed = 0

    def owned(self) -> set[int]:
        with self._lock:
            return set(self._owned)

    def process(self, records: list[Record]) -> None:
        self._inner.process(records)
        self.processed += len(records)
        self._on_record([record.value for record in records])

    def on_assign(self, partitions: list[int]) -> None:
        self._inner.on_assign(partitions)
        with self._lock:
            self._owned.update(partitions)

    def on_revoke(self, partitions: list[int]) -> None:
        self._inner.on_revoke(partitions)
        with self._lock:
            self._owned.difference_update(partitions)


def _consume_group(
    settings: KafkaSettings, group: str, topic: str, decode: Callable, handle: Callable | PartitionedProcessor, *, until: int,
    timeout: float = 30
):
    """Run the real consumer loop until `until` items are handled (or time runs out)."""
    stop = threading.Event()
    seen: list = []

    def count(items: list) -> None:
        seen.extend(items)
        if len(seen) >= until:
            stop.set()

    def handle_and_count(items: list) -> None:
        assert callable(handle)
        handle(items)
        count(items)

    handler = _Tracked(handle, count) if isinstance(handle, PartitionedProcessor) else handle_and_count
    timer = threading.Timer(timeout, stop.set)
    timer.start()
    try:
        consumer = Consumer(consumer_config(settings, group, role="it"))
        dlq = DeadLetterQueue(Producer(producer_config(settings, role="it-dlq")), settings.dead_letter_topic)
        stats = run_consumer(consumer, [topic], decode, handler, dlq, stop=stop, batch_size=100)
    finally:
        timer.cancel()
    return stats, seen


def _wait_for(condition: Callable[[], bool], what: str, timeout: float = 45) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.2)
    raise AssertionError(f"Timed out waiting for {what}")


class _AlertMember:
    """One alert-processor process in the group, running the real consumer loop on a thread."""

    def __init__(self, settings: KafkaSettings, group: str) -> None:
        self.tracked = _Tracked(build_handler(settings, group))
        self._settings, self._group = settings, group
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self.error: BaseException | None = None

    def _run(self) -> None:
        try:
            consumer = Consumer(consumer_config(self._settings, self._group, role="it-member"))
            dlq = DeadLetterQueue(Producer(producer_config(self._settings, role="it-dlq")), self._settings.dead_letter_topic)
            run_consumer(consumer, [self._settings.bars_topic], decode_bar, self.tracked, dlq, stop=self._stop, batch_size=100)
        except BaseException as exc:  # surfaced by the test, which runs on another thread
            self.error = exc

    def __enter__(self) -> "_AlertMember":
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._stop.set()
        self._thread.join(30)
        assert self.error is None, self.error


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

    # A fresh process has empty memory; Kafka assigning it the partitions is what rebuilds it.
    _, redelivered = _consume_group(settings, group, settings.bars_topic, decode_bar, build_handler(settings, group), until=1)

    assert [bar.timestamp for bar in redelivered] == [_bar(25).timestamp]
    alerts = _read_all(settings, settings.alerts_topic, expected=1)
    assert [decode_alert(message.value()).code for message in alerts] == ["volume_spike"]


def test_a_partition_moved_to_a_new_member_arrives_with_its_state_rebuilt(settings: KafkaSettings) -> None:
    tickers = ["MSFT", "AAPL", "NVDA", "AMD", "TSLA", "META", "AMZN", "GOOG"]
    quiet = [_bar(minute, ticker=ticker, close=100.0 if minute % 2 == 0 else 100.1) for minute in range(25) for ticker in tickers]
    _publish(settings, quiet)
    partition_of = {message.key().decode(): message.partition() for message in _read_all(settings, settings.bars_topic, len(quiet))}
    assert set(partition_of.values()) == {0, 1, 2}  # every partition holds some ticker's history
    group = f"{settings.client_id}-alerts"

    with _AlertMember(settings, group) as first:
        _wait_for(lambda: first.tracked.processed == len(quiet), "the first member to process the history")
        with _AlertMember(settings, group) as second:
            # Kafka splits the partitions between the two members: some move from the first to the second.
            _wait_for(lambda: bool(second.tracked.owned()) and not first.tracked.owned() & second.tracked.owned(), "a rebalance")
            moved = min(second.tracked.owned())
            ticker = next(name for name, partition in partition_of.items() if partition == moved)

            _publish(settings, [_bar(25, ticker=ticker, volume=5_000)])
            alerts = _read_all(settings, settings.alerts_topic, expected=1)

            # The second member never saw this ticker's bars, yet it spots the spike: on assignment it rebuilt the
            # partition's state from Kafka. Without that it would have no history and stay silent.
            assert [(decode_alert(message.value()).ticker, decode_alert(message.value()).code) for message in alerts] == [
                (ticker, "volume_spike")
            ]
            assert second.tracked.processed == 1
            assert moved not in first.tracked.owned()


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


def test_watchlist_changes_reach_the_ingestor_and_the_live_chart(settings: KafkaSettings) -> None:
    topic = settings.watchlist_topic
    admin = AdminClient({"bootstrap.servers": BOOTSTRAP})
    for _ in range(20):  # a topic created a moment ago can briefly be unknown to the broker
        try:
            config = next(iter(admin.describe_configs([ConfigResource("topic", topic)]).values())).result()
            break
        except KafkaException:
            time.sleep(0.5)
    assert config["cleanup.policy"].value == "compact"  # Kafka keeps the newest message per key

    api = WatchlistPublisher(Producer(producer_config(settings, role="it-api")), topic)

    def save(*tickers: str) -> None:  # what the API does after each watchlist change
        api.publish_current(lambda: list(tickers))
        assert api.flush(15) == 0

    save("MSFT")
    save("MSFT", "AAPL")
    reader = Consumer(watchlist_consumer_config(settings, "it-ingestor"))
    assert read_latest(reader, topic) == ["MSFT", "AAPL"]  # a starting ingestor gets the newest list

    connections: list[list[str]] = []

    async def scenario() -> frozenset[str] | None:
        updates: asyncio.Queue[list[str]] = asyncio.Queue()
        stop_following = asyncio.Event()
        follower = asyncio.create_task(follow(reader, updates, stop_following))
        hub = BarHub(lambda: Consumer(gateway_consumer_config(settings)), settings.bars_topic, watchlist_topic=topic)
        await hub.start()

        async def alpaca(tickers: list[str]):  # stands in for the Alpaca connection
            connections.append(list(tickers))
            yield {"type": "status", "message": "Subscribed"}
            await asyncio.Event().wait()

        ingestor = asyncio.create_task(run_ingestor(BarPublisher(Producer(producer_config(settings)), settings.bars_topic),
                                                    ["MSFT", "AAPL"], stream=alpaca, updates=updates))
        try:
            await _until(lambda: len(connections) == 1)
            await asyncio.to_thread(save, "MSFT", "AAPL", "NVDA")
            await _until(lambda: len(connections) == 2)  # the ingestor reconnected for the new list
            await _until(lambda: hub.watchlist() == frozenset({"MSFT", "AAPL", "NVDA"}))
            return hub.watchlist()
        finally:
            ingestor.cancel()
            await asyncio.gather(ingestor, return_exceptions=True)
            stop_following.set()
            await follower
            await hub.stop()

    try:
        assert asyncio.run(scenario()) == frozenset({"MSFT", "AAPL", "NVDA"})
    finally:
        reader.close()
    assert connections == [["MSFT", "AAPL"], ["MSFT", "AAPL", "NVDA"]]


async def _until(condition: Callable[[], bool], timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("Timed out")
        await asyncio.sleep(0.1)


class _MemoryStore:
    """Stands in for S3: keeps uploaded objects by key, as a bucket would."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes) -> None:  # noqa: N803 (boto3's argument names)
        self.objects[Key] = Body


def test_the_archiver_writes_every_bar_once_and_commits_past_them(settings: KafkaSettings) -> None:
    import io

    import pyarrow.parquet as pq

    bars = [_bar(minute, ticker=ticker) for minute in range(20) for ticker in ("MSFT", "AAPL", "NVDA")]
    _publish(settings, bars)
    group = f"it-archiver-{uuid.uuid4().hex[:8]}"
    store = _MemoryStore()
    archive = ArchiveSettings(bucket="test", prefix="it", flush_seconds=0.5, max_records=1_000)

    def run_once() -> None:
        consumer = Consumer(consumer_config(settings, group, role="archiver"))
        dlq = DeadLetterQueue(Producer(producer_config(settings, role="archiver-dlq")), settings.dead_letter_topic)
        archiver = S3Archiver(consumer, settings.bars_topic, store, archive, dlq)
        stop = threading.Event()
        thread = threading.Thread(target=archiver.run, args=(stop,))
        thread.start()
        try:
            _wait_for(lambda: archiver.stats.bars >= len(bars), "every bar to be archived")
        finally:
            stop.set()
            thread.join(timeout=20)

    run_once()
    rows = [row for body in store.objects.values() for row in pq.read_table(io.BytesIO(body)).to_pylist()]
    assert sorted(row["event_id"] for row in rows) == sorted(bar.event_id for bar in bars)

    committed = Consumer({"bootstrap.servers": BOOTSTRAP, "group.id": group}).committed(
        [TopicPartition(settings.bars_topic, partition) for partition in range(3)], timeout=10
    )
    assert sum(max(item.offset, 0) for item in committed) == len(bars)  # a restart would start after every bar
