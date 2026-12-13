import asyncio
import json
import threading
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from confluent_kafka import OFFSET_END, KafkaError, KafkaException, TopicPartition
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
from app.streaming.alerts import IntradayAlertDetector, process_bars
from app.streaming.config import DEAD_LETTER_TOPIC
from app.streaming.consumer import DeadLetterQueue, run_consumer
from app.streaming.events import AlertEvent, BarEvent, decode_bar, encode_alert, encode_bar
from app.streaming.gateway import BarHub
from app.streaming.producer import AlertPublisher
from app.streaming.replay import replay_offsets
from app.streaming.stores import insert_alerts, recent_alerts, recent_bars, upsert_bars

START = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)


def _bar(minute: int, *, ticker: str = "MSFT", close: float = 100.0, volume: int = 1_000) -> BarEvent:
    stamp = (START + timedelta(minutes=minute)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return BarEvent(ticker, stamp, close, close, close, close, volume, 10, close, "alpaca_iex")


class _Message:
    def __init__(self, value: bytes | None, *, offset: int = 0, key: bytes | None = b"MSFT", error: Any = None) -> None:
        self._value, self._offset, self._key, self._error = value, offset, key, error

    def error(self) -> Any:
        return self._error

    def value(self) -> bytes | None:
        return self._value

    def key(self) -> bytes | None:
        return self._key

    def headers(self) -> list[tuple[str, bytes]]:
        return [("event-id", b"original")]

    def topic(self) -> str:
        return "market.bars.1m"

    def partition(self) -> int:
        return 3

    def offset(self) -> int:
        return self._offset


class _Consumer:
    """Hands out prepared batches, then asks the loop to stop."""

    def __init__(self, batches: list[list[_Message]], stop: threading.Event, commit_error: KafkaError | None = None) -> None:
        self.batches, self.stop, self.commit_error = batches, stop, commit_error
        self.commits = 0
        self.closed = False
        self.subscribed: list[str] = []

    def subscribe(self, topics: list[str]) -> None:
        self.subscribed = topics

    def consume(self, num_messages: int = 1, timeout: float = 1) -> list[_Message]:
        if not self.batches:
            self.stop.set()
            return []
        return self.batches.pop(0)

    def commit(self, asynchronous: bool = True) -> None:
        if self.commit_error is not None:
            raise KafkaException(self.commit_error)
        self.commits += 1

    def close(self) -> None:
        self.closed = True


class _Producer:
    def __init__(self, unconfirmed: int = 0) -> None:
        self.produced: list[dict[str, Any]] = []
        self.unconfirmed = unconfirmed

    def produce(self, topic: str, **kwargs: Any) -> None:
        self.produced.append({"topic": topic, **kwargs})

    def poll(self, timeout: float = 0) -> int:
        return 0

    def flush(self, timeout: float = 0) -> int:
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
    consumer = _HubConsumer([_Message(b"bad"), _encoded(_bar(7))])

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


class _FakeHub:
    def __init__(self) -> None:
        self.unsubscribed: list[str] = []

    def subscribe(self, ticker: str) -> asyncio.Queue[BarEvent]:
        queue: asyncio.Queue[BarEvent] = asyncio.Queue()
        queue.put_nowait(_bar(5, ticker=ticker))
        return queue

    def unsubscribe(self, ticker: str, queue: object) -> None:
        self.unsubscribed.append(ticker)


def test_chart_websocket_sends_stored_history_then_live_bars_from_kafka(monkeypatch: pytest.MonkeyPatch) -> None:
    hub = _FakeHub()
    monkeypatch.setattr(gateway, "_hub", hub)
    monkeypatch.setattr(candles_route, "_stored_history", lambda ticker: [_bar(3, ticker=ticker), _bar(4, ticker=ticker)])

    with TestClient(app).websocket_connect("/ws/candles?ticker=msft") as socket:
        messages = [socket.receive_json() for _ in range(5)]

    assert [message["type"] for message in messages] == ["status", "bar", "bar", "status", "bar"]
    assert messages[3]["message"] == "Loaded 2 stored bars. Waiting for the next bar."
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
