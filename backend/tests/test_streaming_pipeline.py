import asyncio
import json
import threading
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from confluent_kafka import OFFSET_BEGINNING, OFFSET_END, KafkaError, KafkaException, TopicPartition
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.routes import candles as candles_route
from app.db import models
from app.db.models import Base
from app.db.session import get_db
from app.main import app
from app.streaming import gateway
from app.streaming.alerts import AlertProcessor, IntradayAlertDetector, process_bars, warm_up
from app.streaming.config import DEAD_LETTER_TOPIC
from app.streaming.consumer import DeadLetterQueue, Record, run_consumer
from app.streaming.events import AlertEvent, BarEvent, decode_bar, encode_alert, encode_bar
from app.streaming.gateway import BarHub
from app.streaming.producer import AlertPublisher
from app.streaming.replay import replay_offsets
from app.streaming.stores import insert_alerts, recent_alerts, recent_bars, upsert_bars
from app.streaming.watchlist import encode_watchlist

START = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)


def _bar(minute: int, *, ticker: str = "MSFT", close: float = 100.0, volume: int = 1_000) -> BarEvent:
    stamp = (START + timedelta(minutes=minute)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return BarEvent(ticker, stamp, close, close, close, close, volume, 10, close, "alpaca_iex")


class _Message:
    def __init__(
        self,
        value: bytes | None,
        *,
        offset: int = 0,
        key: bytes | None = b"MSFT",
        error: Any = None,
        partition: int = 3,
        topic: str = "market.bars.1m",
    ) -> None:
        self._value, self._offset, self._key, self._error, self._partition = value, offset, key, error, partition
        self._topic = topic

    def error(self) -> Any:
        return self._error

    def value(self) -> bytes | None:
        return self._value

    def key(self) -> bytes | None:
        return self._key

    def headers(self) -> list[tuple[str, bytes]]:
        return [("event-id", b"original")]

    def topic(self) -> str:
        return self._topic

    def partition(self) -> int:
        return self._partition

    def offset(self) -> int:
        return self._offset


class _Consumer:
    """Hands out prepared batches, then asks the loop to stop. A ("assign" | "revoke", partitions) step runs that
    rebalance callback instead, the way the real client does inside consume()."""

    def __init__(
        self, batches: list[Any], stop: threading.Event, commit_error: KafkaError | None = None
    ) -> None:
        self.batches, self.stop, self.commit_error = batches, stop, commit_error
        self.commits = 0
        self.closed = False
        self.subscribed: list[str] = []
        self.callbacks: dict[str, Any] = {}

    def subscribe(self, topics: list[str], **callbacks: Any) -> None:
        self.subscribed = topics
        self.callbacks = callbacks

    def consume(self, num_messages: int = 1, timeout: float = 1) -> list[_Message]:
        if not self.batches:
            self.stop.set()
            return []
        step = self.batches.pop(0)
        if isinstance(step, tuple):
            kind, partitions = step
            self.callbacks[f"on_{kind}"](self, [TopicPartition("market.bars.1m", partition) for partition in partitions])
            return []
        return step

    def commit(self, asynchronous: bool = True) -> None:
        if self.commit_error is not None:
            raise KafkaException(self.commit_error)
        self.commits += 1

    def close(self) -> None:
        self.closed = True


class _Producer:
    """`unconfirmed`: messages still queued after flush. `delivery_error`: what the broker answers for each one;
    a failed message leaves the queue too, so flush alone cannot tell success from failure."""

    def __init__(self, unconfirmed: int = 0, delivery_error: Any = None) -> None:
        self.produced: list[dict[str, Any]] = []
        self.unconfirmed = unconfirmed
        self.delivery_error = delivery_error
        self._callbacks: list[Any] = []

    def produce(self, topic: str, **kwargs: Any) -> None:
        self.produced.append({"topic": topic, **kwargs})
        if kwargs.get("on_delivery") is not None:
            self._callbacks.append(kwargs["on_delivery"])

    def poll(self, timeout: float = 0) -> int:
        return 0

    def flush(self, timeout: float = 0) -> int:
        callbacks, self._callbacks = self._callbacks, []
        for callback in callbacks:
            callback(self.delivery_error, None)
        return self.unconfirmed


def _encoded(bar: BarEvent, offset: int = 0) -> _Message:
    return _Message(encode_bar(bar)[1], offset=offset)


# --- the at-least-once consumer loop ------------------------------------------------------------


def test_offsets_are_committed_only_after_each_batch_is_handled() -> None:
    stop = threading.Event()
    handled: list[list[str]] = []
    consumer = _Consumer([[_encoded(_bar(0)), _encoded(_bar(1))], [_encoded(_bar(2))]], stop)

    def handle(bars: list[BarEvent]) -> None:
        assert consumer.commits == len(handled)  # nothing committed for this batch yet
        handled.append([bar.timestamp[11:16] for bar in bars])

    stats = run_consumer(consumer, ["market.bars.1m"], decode_bar, handle, DeadLetterQueue(_Producer(), DEAD_LETTER_TOPIC), stop=stop)
    assert consumer.callbacks == {}  # a stateless handler does not care which partitions it owns

    assert handled == [["15:00", "15:01"], ["15:02"]]
    assert consumer.commits == 2
    assert (stats.batches, stats.processed, stats.dead_lettered) == (2, 3, 0)
    assert consumer.closed


def test_a_failing_handler_leaves_the_batch_uncommitted_for_redelivery() -> None:
    stop = threading.Event()
    consumer = _Consumer([[_encoded(_bar(0))]], stop)

    def database_down(bars: list[BarEvent]) -> None:
        raise ConnectionError("database unavailable")

    with pytest.raises(ConnectionError):
        run_consumer(consumer, ["market.bars.1m"], decode_bar, database_down, DeadLetterQueue(_Producer(), DEAD_LETTER_TOPIC), stop=stop)

    assert consumer.commits == 0
    assert consumer.closed


def test_poison_messages_go_to_the_dead_letter_topic_with_their_origin() -> None:
    stop = threading.Event()
    producer = _Producer()
    handled: list[BarEvent] = []
    future_schema = json.dumps({**json.loads(encode_bar(_bar(1))[1]), "schema_version": 9}).encode()
    consumer = _Consumer([[_Message(b"{not json", offset=41), _Message(future_schema, offset=42), _encoded(_bar(2), 43)]], stop)

    stats = run_consumer(consumer, ["market.bars.1m"], decode_bar, handled.extend, DeadLetterQueue(producer, DEAD_LETTER_TOPIC), stop=stop)

    assert [bar.timestamp for bar in handled] == [_bar(2).timestamp]
    assert stats.dead_lettered == 2
    assert consumer.commits == 1  # the partition moves on instead of retrying poison forever
    first = producer.produced[0]
    headers = dict(first["headers"])
    assert first["topic"] == DEAD_LETTER_TOPIC
    assert first["value"] == b"{not json"
    assert headers["dlq-source"] == b"market.bars.1m/3/41"
    assert headers["dlq-reason"].startswith(b"JSONDecodeError")
    assert headers["event-id"] == b"original"  # original headers are kept


def test_poison_messages_are_not_skipped_until_the_dead_letter_write_is_confirmed() -> None:
    stop = threading.Event()
    consumer = _Consumer([[_Message(b"garbage")]], stop)

    dlq = DeadLetterQueue(_Producer(unconfirmed=1), DEAD_LETTER_TOPIC)

    with pytest.raises(RuntimeError, match="not confirmed"):
        run_consumer(consumer, ["market.bars.1m"], decode_bar, lambda bars: None, dlq, stop=stop)

    assert consumer.commits == 0


def test_a_failed_dead_letter_write_blocks_the_commit_even_with_an_empty_queue() -> None:
    stop = threading.Event()
    consumer = _Consumer([[_Message(b"garbage")]], stop)
    dlq = DeadLetterQueue(_Producer(unconfirmed=0, delivery_error="Message timed out"), DEAD_LETTER_TOPIC)

    with pytest.raises(RuntimeError, match="not confirmed"):
        run_consumer(consumer, ["market.bars.1m"], decode_bar, lambda bars: None, dlq, stop=stop)

    assert consumer.commits == 0


@pytest.mark.parametrize(
    "change",
    [
        {"timestamp": "invalid"},
        {"close": "100.5"},
        {"volume": 1.5},
        {"schema_version": 1e400},  # parses to infinity
        {"volume": 2**63},  # valid JSON, but too big for a 64-bit column
        {"trade_count": -(2**63) - 1},
    ],
    ids=["bad-timestamp", "string-price", "fractional-volume", "infinite-version", "volume-over-int64", "trades-under-int64"],
)
def test_messages_with_invalid_fields_are_dead_lettered_instead_of_crashing_later(change: dict[str, Any]) -> None:
    stop = threading.Event()
    producer = _Producer()
    handled: list[BarEvent] = []
    raw = json.dumps({**json.loads(encode_bar(_bar(1))[1]), **change}).encode()
    consumer = _Consumer([[_Message(raw, offset=7), _encoded(_bar(2), 8)]], stop)

    stats = run_consumer(consumer, ["market.bars.1m"], decode_bar, handled.extend, DeadLetterQueue(producer, DEAD_LETTER_TOPIC), stop=stop)

    assert [bar.timestamp for bar in handled] == [_bar(2).timestamp]
    assert (stats.dead_lettered, consumer.commits) == (1, 1)
    assert producer.produced[0]["value"] == raw


@pytest.mark.parametrize(
    ("code", "tolerated"),
    [(KafkaError.REBALANCE_IN_PROGRESS, True), (KafkaError._NO_OFFSET, True), (KafkaError.TOPIC_AUTHORIZATION_FAILED, False)],
)
def test_commit_failures_from_a_rebalance_are_tolerated_but_others_are_not(code: int, tolerated: bool) -> None:
    stop = threading.Event()
    consumer = _Consumer([[_encoded(_bar(0))]], stop, commit_error=KafkaError(code))
    dlq = DeadLetterQueue(_Producer(), DEAD_LETTER_TOPIC)

    if tolerated:
        run_consumer(consumer, ["market.bars.1m"], decode_bar, lambda bars: None, dlq, stop=stop)
    else:
        with pytest.raises(KafkaException):
            run_consumer(consumer, ["market.bars.1m"], decode_bar, lambda bars: None, dlq, stop=stop)


# --- idempotent stores ----------------------------------------------------------------------------


@pytest.fixture
def db() -> Session:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as session:
        yield session


def _count(db: Session, model: type) -> int:
    return db.scalar(select(func.count()).select_from(model)) or 0


def test_redelivered_bars_do_not_create_duplicate_rows(db: Session) -> None:
    batch = [_bar(0), _bar(1), _bar(0, ticker="AAPL")]

    upsert_bars(db, batch)
    upsert_bars(db, batch)  # Kafka redelivered the whole batch

    assert _count(db, models.MinuteBar) == 3


def test_a_corrected_bar_replaces_the_original_and_the_last_copy_in_a_batch_wins(db: Session) -> None:
    upsert_bars(db, [_bar(0, close=100.0)])
    upsert_bars(db, [_bar(0, close=101.0), _bar(0, close=102.0)])

    rows = recent_bars(db, "MSFT")
    assert len(rows) == 1
    assert rows[0].close == 102.0
    assert rows[0].timestamp == "2026-12-11T15:00:00Z"  # same format the chart uses to match candles


def test_recent_bars_returns_the_latest_bars_oldest_first(db: Session) -> None:
    upsert_bars(db, [_bar(minute) for minute in range(5)])

    assert [bar.timestamp[11:16] for bar in recent_bars(db, "msft", limit=3)] == ["15:02", "15:03", "15:04"]


def test_repeated_alerts_are_stored_once(db: Session) -> None:
    alert = AlertEvent("MSFT", _bar(0).timestamp, "volume_spike", "Intraday volume spike", "5.0x", 2)

    insert_alerts(db, [alert, alert])
    insert_alerts(db, [alert])

    assert _count(db, models.IntradayAlert) == 1


def test_recent_alerts_only_returns_the_requested_window(db: Session) -> None:
    now = datetime.now(UTC).replace(second=0, microsecond=0, tzinfo=None)
    fresh = AlertEvent("MSFT", now.isoformat() + "Z", "volume_spike", "Spike", "x", 2)
    stale = AlertEvent("MSFT", (now - timedelta(hours=30)).isoformat() + "Z", "volume_spike", "Spike", "x", 2)
    insert_alerts(db, [fresh, stale])

    assert [row.alert_id for row in recent_alerts(db, since_hours=24)] == [fresh.alert_id]


# --- the intraday alert processor -----------------------------------------------------------------


def _quiet_history(ticker: str = "MSFT", minutes: int = 25) -> list[BarEvent]:
    # Steady volume and small alternating moves of about ±0.1%.
    return [_bar(minute, ticker=ticker, close=100.0 if minute % 2 == 0 else 100.1) for minute in range(minutes)]


def _feed(detector: IntradayAlertDetector, bars: list[BarEvent]) -> list[AlertEvent]:
    return [alert for bar in bars for alert in detector.observe(bar)]


def test_no_alerts_while_a_ticker_is_still_building_history() -> None:
    detector = IntradayAlertDetector()

    assert _feed(detector, [_bar(0), _bar(1, volume=50_000, close=110.0)]) == []


def test_volume_spike_is_flagged_with_an_explanation() -> None:
    detector = IntradayAlertDetector()
    _feed(detector, _quiet_history())

    alerts = detector.observe(_bar(25, close=100.0, volume=5_000))

    assert [alert.code for alert in alerts] == ["volume_spike"]
    assert alerts[0].detail == "Volume of 5,000 is 5.0x the average of the previous 25 minutes."
    assert alerts[0].alert_id == "MSFT:2026-12-11T15:25:00Z:volume_spike"


def test_abnormal_one_minute_move_is_flagged() -> None:
    detector = IntradayAlertDetector()
    _feed(detector, _quiet_history())

    alerts = detector.observe(_bar(25, close=101.2))  # +1.2% from 100.0, after ±0.1% minutes

    assert [alert.code for alert in alerts] == ["abnormal_move"]
    assert alerts[0].detail.startswith("Price moved +1.20% in one minute")


def test_a_jump_across_a_gap_is_not_called_a_one_minute_move() -> None:
    detector = IntradayAlertDetector()
    _feed(detector, _quiet_history())

    # The next bar comes an hour later (a pause in trading), 1.2% above the last close.
    assert detector.observe(_bar(85, close=101.2)) == []
    # Contiguous minutes after the gap are judged normally again.
    assert [alert.code for alert in detector.observe(_bar(86, close=102.5))] == ["abnormal_move"]


def test_redelivered_or_late_bars_do_not_count_twice() -> None:
    detector = IntradayAlertDetector()
    history = _quiet_history()
    _feed(detector, history)

    assert detector.observe(history[-1]) == []  # duplicate
    assert detector.observe(_bar(3, volume=50_000)) == []  # late bar from an earlier minute


def test_state_is_kept_per_ticker() -> None:
    detector = IntradayAlertDetector()
    _feed(detector, _quiet_history("MSFT"))

    assert detector.observe(_bar(25, ticker="AAPL", volume=50_000)) == []  # AAPL has no history yet


def test_alerts_must_be_confirmed_before_the_batch_counts_as_done() -> None:
    detector = IntradayAlertDetector()
    bars = [*_quiet_history(), _bar(25, volume=5_000)]

    sent = process_bars(detector, AlertPublisher(_Producer(), "alerts.intraday"), bars)
    assert sent == 1

    with pytest.raises(RuntimeError, match="not confirmed"):
        process_bars(IntradayAlertDetector(), AlertPublisher(_Producer(unconfirmed=1), "alerts.intraday"), bars)


def test_an_alert_kafka_rejected_fails_the_batch_but_not_later_batches() -> None:
    producer = _Producer(unconfirmed=0, delivery_error="Broker: Not enough in-sync replicas")
    publisher = AlertPublisher(producer, "alerts.intraday")
    detector = IntradayAlertDetector()

    with pytest.raises(RuntimeError, match="not confirmed"):
        process_bars(detector, publisher, [*_quiet_history(), _bar(25, volume=5_000)])

    producer.delivery_error = None
    assert process_bars(detector, publisher, [_bar(26, volume=6_000)]) == 1  # the earlier failure is not held against it


class _RecordingProcessor:
    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []

    def process(self, records: list[Record[BarEvent]]) -> None:
        self.events.append(("process", [(record.partition, record.value.timestamp[11:16]) for record in records]))

    def on_assign(self, partitions: list[int]) -> None:
        self.events.append(("assign", partitions))

    def on_revoke(self, partitions: list[int]) -> None:
        self.events.append(("revoke", partitions))


def test_a_stateful_processor_hears_about_partitions_before_and_after_their_messages() -> None:
    stop = threading.Event()
    processor = _RecordingProcessor()
    batch = [_Message(encode_bar(_bar(0))[1], partition=3), _Message(encode_bar(_bar(1, ticker="AAPL"))[1], partition=0)]
    consumer = _Consumer([("assign", [0, 3]), batch, ("revoke", [3])], stop)

    run_consumer(consumer, ["market.bars.1m"], decode_bar, processor, DeadLetterQueue(_Producer(), DEAD_LETTER_TOPIC), stop=stop)

    assert processor.events == [("assign", [0, 3]), ("process", [(3, "15:00"), (0, "15:01")]), ("revoke", [3])]
    assert consumer.callbacks["on_lost"] is consumer.callbacks["on_revoke"]  # lost partitions are dropped too


def _rebuild_from(kafka: dict[int, list[BarEvent]], calls: list[list[int]]) -> Any:
    """A stand-in for warm_up: replays what Kafka holds before the committed offset of each partition."""

    def rebuild(detectors: dict[int, IntradayAlertDetector]) -> int:
        calls.append(sorted(detectors))
        for partition, detector in detectors.items():
            for bar in kafka.get(partition, []):
                detector.observe(bar)
        return sum(len(kafka.get(partition, [])) for partition in detectors)

    return rebuild


def test_alert_processor_keeps_separate_state_for_each_partition() -> None:
    calls: list[list[int]] = []
    producer = _Producer()
    processor = AlertProcessor(AlertPublisher(producer, "alerts.intraday"), _rebuild_from({0: _quiet_history()}, calls))

    processor.on_assign([0, 1])
    processor.process([Record(0, _bar(25, volume=5_000)), Record(1, _bar(25, ticker="AAPL", volume=5_000))])

    assert calls == [[0, 1]]
    assert processor.partitions == [0, 1]
    # MSFT's partition was rebuilt with 25 quiet minutes, so its spike stands out; AAPL has no history yet.
    assert [message["key"] for message in producer.produced] == [b"MSFT"]


def test_a_partition_that_moves_away_and_back_is_rebuilt_instead_of_reusing_stale_memory() -> None:
    quiet = _quiet_history()  # volume 1,000 a minute
    busy = [_bar(minute, close=100.0 if minute % 2 == 0 else 100.1, volume=10_000) for minute in range(25, 55)]
    kafka = {0: quiet}
    calls: list[list[int]] = []
    producer = _Producer()
    processor = AlertProcessor(AlertPublisher(producer, "alerts.intraday"), _rebuild_from(kafka, calls))

    processor.on_assign([0])
    processor.on_revoke([0])
    assert processor.partitions == []
    # Another member owned partition 0 for 30 minutes, when volume settled at 10,000 a minute, then it came back.
    kafka[0] = [*quiet, *busy]
    processor.on_assign([0])
    processor.process([Record(0, _bar(55, close=100.1, volume=12_000))])

    assert calls == [[0], [0]]
    # 12,000 is ordinary next to the last 30 minutes. Memory from before the move (1,000 a minute) would have
    # called it a 12x volume spike.
    assert producer.produced == []


class _WarmUpConsumer:
    def __init__(self, committed: dict[int, int], watermarks: dict[int, tuple[int, int]], messages: list[_Message]) -> None:
        self.committed_offsets, self.watermarks, self.messages = committed, watermarks, messages
        self.assigned: list[tuple[int, int]] = []

    def committed(self, partitions: list[TopicPartition], timeout: float = 10) -> list[TopicPartition]:
        return [TopicPartition(item.topic, item.partition, self.committed_offsets[item.partition]) for item in partitions]

    def get_watermark_offsets(self, partition: TopicPartition, timeout: float = 10) -> tuple[int, int]:
        return self.watermarks[partition.partition]

    def assign(self, partitions: list[TopicPartition]) -> None:
        self.assigned = [(item.partition, item.offset) for item in partitions]

    def consume(self, num_messages: int = 1, timeout: float = 1) -> list[_Message]:
        starts = dict(self.assigned)
        batch = [m for m in self.messages if m.partition() in starts and m.offset() >= starts[m.partition()]]
        self.messages = []
        return batch


def _partition_log(bars: list[BarEvent], partition: int = 0) -> list[_Message]:
    return [_Message(encode_bar(bar)[1], offset=offset, partition=partition) for offset, bar in enumerate(bars)]


def test_restart_rebuilds_detector_state_so_a_redelivered_batch_still_alerts() -> None:
    # Offsets 0-24 were processed and committed; offset 25 (a volume spike) failed before its commit.
    spike = _bar(25, volume=5_000)
    log = _partition_log([*_quiet_history(), spike])
    consumer = _WarmUpConsumer(committed={0: 25, 1: -1}, watermarks={0: (0, 26), 1: (0, 0)}, messages=log)
    detector = IntradayAlertDetector()

    replayed = warm_up({0: detector, 1: IntradayAlertDetector()}, consumer, "market.bars.1m")

    assert replayed == 25  # stops at the committed offset; the spike is left for the normal loop
    assert consumer.assigned == [(0, 0)]  # partition 1 was never committed, so the group reads it from the start anyway
    assert [alert.code for alert in detector.observe(spike)] == ["volume_spike"]


def test_warm_up_reads_only_a_bounded_tail_of_each_partition() -> None:
    log = _partition_log(_quiet_history())
    consumer = _WarmUpConsumer(committed={0: 25}, watermarks={0: (0, 25)}, messages=log)

    assert warm_up({0: IntradayAlertDetector()}, consumer, "market.bars.1m", messages_per_partition=10) == 10
    assert consumer.assigned == [(0, 15)]


def test_warm_up_does_nothing_for_a_group_that_has_never_committed() -> None:
    consumer = _WarmUpConsumer(committed={0: -1001}, watermarks={0: (0, 25)}, messages=_partition_log(_quiet_history()))

    assert warm_up({0: IntradayAlertDetector()}, consumer, "market.bars.1m") == 0
    assert consumer.assigned == []


# --- replay ---------------------------------------------------------------------------------------


class _TopicMeta:
    def __init__(self, partitions: list[int] | None) -> None:
        self.error = None
        self.partitions = {partition: object() for partition in partitions or []}


class _ReplayConsumer:
    def __init__(self, partitions: list[int] | None, found: dict[int, int], watermarks: dict[int, tuple[int, int]]) -> None:
        self.meta, self.found, self.watermarks = partitions, found, watermarks
        self.requested_ms: list[int] = []

    def list_topics(self, topic: str, timeout: float = 10) -> Any:
        topics = {} if self.meta is None else {topic: _TopicMeta(self.meta)}
        return type("Metadata", (), {"topics": topics})()

    def offsets_for_times(self, partitions: list[TopicPartition], timeout: float = 10) -> list[TopicPartition]:
        self.requested_ms = [item.offset for item in partitions]
        return [TopicPartition(item.topic, item.partition, self.found[item.partition]) for item in partitions]

    def get_watermark_offsets(self, partition: TopicPartition, timeout: float = 10) -> tuple[int, int]:
        return self.watermarks[partition.partition]


def test_replay_finds_the_first_offset_at_or_after_a_time_in_every_partition() -> None:
    since = datetime(2026, 12, 11, 14, 30, tzinfo=UTC)
    consumer = _ReplayConsumer([1, 0], found={0: 120, 1: -1}, watermarks={0: (0, 500), 1: (10, 300)})

    offsets = replay_offsets(consumer, "market.bars.1m", since=since)

    assert consumer.requested_ms == [int(since.timestamp() * 1000)] * 2
    # Partition 1 has nothing that recent, so it restarts at its end and only reads new messages.
    assert [(item.partition, item.offset) for item in offsets] == [(0, 120), (1, 300)]


def test_replay_does_not_skip_a_message_that_arrives_during_the_lookup() -> None:
    class Arriving(_ReplayConsumer):
        def offsets_for_times(self, partitions: list[TopicPartition], timeout: float = 10) -> list[TopicPartition]:
            found = super().offsets_for_times(partitions, timeout)
            self.watermarks = {0: (0, 1)}  # a new message lands at offset 0 right after the lookup
            return found

    consumer = Arriving([0], found={0: -1}, watermarks={0: (0, 0)})

    offsets = replay_offsets(consumer, "market.bars.1m", since=datetime(2026, 12, 11, tzinfo=UTC))

    assert [(item.partition, item.offset) for item in offsets] == [(0, 0)]


def test_replay_from_the_beginning_uses_the_oldest_retained_offsets() -> None:
    consumer = _ReplayConsumer([0, 1], found={}, watermarks={0: (40, 500), 1: (0, 300)})

    offsets = replay_offsets(consumer, "market.bars.1m", since=None)

    assert [(item.partition, item.offset) for item in offsets] == [(0, 40), (1, 0)]


def test_replay_refuses_a_topic_that_does_not_exist() -> None:
    with pytest.raises(ValueError, match="does not exist"):
        replay_offsets(_ReplayConsumer(None, {}, {}), "market.bars.1m", since=None)


# --- live chart gateway ---------------------------------------------------------------------------


def test_hub_delivers_bars_only_to_tabs_watching_that_ticker() -> None:
    async def scenario() -> None:
        hub = BarHub(lambda: None, "market.bars.1m", queue_size=2)  # type: ignore[arg-type, return-value]
        msft, aapl = hub.subscribe("msft"), hub.subscribe("AAPL")
        for minute in range(3):
            hub.dispatch(_bar(minute))

        assert aapl.empty()
        # A slow tab keeps the newest bars and drops the oldest instead of blocking the hub.
        assert [msft.get_nowait().timestamp[11:16] for _ in range(2)] == ["15:01", "15:02"]
        hub.unsubscribe("MSFT", msft)
        hub.dispatch(_bar(4))
        assert msft.empty()

    asyncio.run(scenario())


def test_hub_remembers_the_latest_bars_of_each_ticker() -> None:
    hub = BarHub(lambda: None, "market.bars.1m", recent_size=2)  # type: ignore[arg-type, return-value]
    for minute in range(4):
        hub.dispatch(_bar(minute))

    assert [bar.timestamp[11:16] for bar in hub.recent("msft")] == ["15:02", "15:03"]
    assert hub.recent("AAPL") == []


class _HubConsumer:
    def __init__(self, messages: list[_Message]) -> None:
        self.messages = messages
        self.assigned: list[TopicPartition] = []
        self.closed = False

    def list_topics(self, topic: str, timeout: float = 5) -> Any:
        return type("Metadata", (), {"topics": {topic: _TopicMeta([0, 1, 2])}})()

    def assign(self, partitions: list[TopicPartition]) -> None:
        self.assigned = partitions

    def consume(self, num_messages: int = 1, timeout: float = 0.5) -> list[_Message]:
        batch, self.messages = self.messages, []
        return batch

    def close(self) -> None:
        self.closed = True


def test_hub_reads_every_partition_from_the_newest_message() -> None:
    infinite_version = json.dumps({**json.loads(encode_bar(_bar(6))[1]), "schema_version": 1e400}).encode()
    consumer = _HubConsumer([_Message(b"bad"), _Message(infinite_version), _encoded(_bar(7))])

    async def scenario() -> str:
        hub = BarHub(lambda: consumer, "market.bars.1m")
        queue = hub.subscribe("MSFT")
        await hub.start()
        bar = await asyncio.wait_for(queue.get(), timeout=5)
        await hub.stop()
        return bar.timestamp

    assert asyncio.run(scenario()) == _bar(7).timestamp
    assert [(item.partition, item.offset) for item in consumer.assigned] == [(0, OFFSET_END), (1, OFFSET_END), (2, OFFSET_END)]
    assert consumer.closed


def test_hub_also_reads_the_whole_watchlist_topic() -> None:
    watchlist = _Message(encode_watchlist(["aapl", "MSFT"])[1], topic="watchlist.tickers")
    consumer = _HubConsumer([watchlist, _encoded(_bar(7))])

    async def scenario() -> frozenset[str] | None:
        hub = BarHub(lambda: consumer, "market.bars.1m", watchlist_topic="watchlist.tickers")
        assert hub.watchlist() is None  # not known until read
        queue = hub.subscribe("MSFT")
        await hub.start()
        await asyncio.wait_for(queue.get(), timeout=5)  # the watchlist came first, so it is applied by now
        await hub.stop()
        return hub.watchlist()

    assert asyncio.run(scenario()) == frozenset({"AAPL", "MSFT"})
    assert (consumer.assigned[-1].topic, consumer.assigned[-1].offset) == ("watchlist.tickers", OFFSET_BEGINNING)


class _FakeHub:
    def __init__(
        self, recent: list[int] | None = None, queued: list[int] | None = None, watchlist: frozenset[str] | None = None
    ) -> None:
        self.unsubscribed: list[str] = []
        self._recent = recent or []
        self._queued = [5] if queued is None else queued
        self._watchlist = watchlist

    def watchlist(self) -> frozenset[str] | None:
        return self._watchlist

    def subscribe(self, ticker: str) -> asyncio.Queue[BarEvent]:
        queue: asyncio.Queue[BarEvent] = asyncio.Queue()
        for minute in self._queued:
            queue.put_nowait(_bar(minute, ticker=ticker))
        return queue

    def recent(self, ticker: str) -> list[BarEvent]:
        return [_bar(minute, ticker=ticker) for minute in self._recent]

    def unsubscribe(self, ticker: str, queue: object) -> None:
        self.unsubscribed.append(ticker)


def test_chart_websocket_sends_stored_history_then_live_bars_from_kafka(monkeypatch: pytest.MonkeyPatch) -> None:
    hub = _FakeHub()
    monkeypatch.setattr(gateway, "_hub", hub)
    monkeypatch.setattr(candles_route, "_stored_history", lambda ticker: [_bar(3, ticker=ticker), _bar(4, ticker=ticker)])

    with TestClient(app).websocket_connect("/ws/candles?ticker=msft") as socket:
        messages = [socket.receive_json() for _ in range(5)]

    assert [message["type"] for message in messages] == ["status", "bar", "bar", "status", "bar"]
    assert messages[3]["message"] == "Loaded 2 recent bars. Waiting for the next bar."
    assert messages[4] == {
        "type": "bar",
        "ticker": "MSFT",
        "timestamp": "2026-12-11T15:05:00Z",
        "open": 100.0,
        "high": 100.0,
        "low": 100.0,
        "close": 100.0,
        "volume": 1_000,
        "trade_count": 10,
        "vwap": 100.0,
        "source": "alpaca_iex",
    }
    assert hub.unsubscribed == ["MSFT"]


def test_chart_history_includes_bars_the_store_has_not_saved_yet_and_sends_each_once(monkeypatch: pytest.MonkeyPatch) -> None:
    # The store has 3-4; the gateway already passed on 4-5; the queue then repeats 5 and brings 6.
    monkeypatch.setattr(gateway, "_hub", _FakeHub(recent=[4, 5], queued=[5, 6]))
    monkeypatch.setattr(candles_route, "_stored_history", lambda ticker: [_bar(3, ticker=ticker), _bar(4, ticker=ticker)])

    with TestClient(app).websocket_connect("/ws/candles?ticker=msft") as socket:
        messages = [socket.receive_json() for _ in range(6)]

    bars = [message["timestamp"][11:16] for message in messages if message["type"] == "bar"]
    assert bars == ["15:03", "15:04", "15:05", "15:06"]
    assert messages[4]["message"] == "Loaded 3 recent bars. Waiting for the next bar."


@pytest.mark.parametrize(
    ("ticker", "watchlist", "message"),
    [
        ("AAPL", frozenset({"MSFT"}), "AAPL is not on the watchlist, so the live stream does not carry it."),
        ("AAPL", frozenset({"AAPL"}), "No bars for AAPL yet. New bars arrive each minute while the US market is open."),
        ("AAPL", None, "No bars for AAPL yet. The live stream carries the US tickers on the watchlist."),
        ("BHP.AX", frozenset({"BHP.AX"}), "No live bars for BHP.AX: the live stream comes from Alpaca"),
    ],
)
def test_chart_says_why_a_ticker_has_no_bars(
    monkeypatch: pytest.MonkeyPatch, ticker: str, watchlist: frozenset[str] | None, message: str
) -> None:
    monkeypatch.setattr(gateway, "_hub", _FakeHub(queued=[], watchlist=watchlist))
    monkeypatch.setattr(candles_route, "_stored_history", lambda ticker: [])

    with TestClient(app).websocket_connect(f"/ws/candles?ticker={ticker}") as socket:
        messages = [socket.receive_json() for _ in range(2)]

    assert messages[1]["message"].startswith(message)


# --- intraday alerts API --------------------------------------------------------------------------


def test_alerts_api_returns_stored_alerts_and_whether_streaming_is_on(monkeypatch: pytest.MonkeyPatch, db: Session) -> None:
    now = datetime.now(UTC).replace(second=0, microsecond=0, tzinfo=None)
    insert_alerts(db, [AlertEvent("NVDA", now.isoformat() + "Z", "abnormal_move", "Abnormal one-minute move", "x", 2)])
    app.dependency_overrides[get_db] = lambda: db
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092")
    try:
        body = TestClient(app).get("/api/alerts/intraday").json()
    finally:
        app.dependency_overrides.clear()

    assert body["streaming_enabled"] is True
    assert [alert["ticker"] for alert in body["alerts"]] == ["NVDA"]
    assert body["alerts"][0]["minute"].endswith(("Z", "+00:00"))


def test_alerts_api_is_empty_and_off_without_kafka(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KAFKA_BOOTSTRAP_SERVERS", raising=False)

    assert TestClient(app).get("/api/alerts/intraday").json() == {"streaming_enabled": False, "alerts": []}


def test_alert_messages_round_trip() -> None:
    alert = AlertEvent("MSFT", _bar(0).timestamp, "volume_spike", "Spike", "x", 2)
    key, value, headers = encode_alert(alert)

    assert key == b"MSFT"
    assert dict(headers)["event-id"] == alert.alert_id.encode()
