import json
import threading
from collections.abc import Iterator
from typing import Any

import pytest
from confluent_kafka import KafkaError, KafkaException, TopicPartition
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import models
from app.db import session as db_session
from app.db.models import Base
from app.main import app
from app.services import watchlist as watchlist_service
from app.streaming import topics
from app.streaming import watchlist as watchlist_topic
from app.streaming.config import WATCHLIST_TOPIC, KafkaSettings
from app.streaming.events import DECODE_ERRORS
from app.streaming.watchlist import (
    WatchlistPublisher,
    decode_watchlist,
    encode_watchlist,
    publish_at_startup,
    read_latest,
    streamable,
)

SETTINGS = KafkaSettings(bootstrap_servers="kafka:9092")


class _Producer:
    def __init__(self, error: Exception | None = None) -> None:
        self.produced: list[dict[str, Any]] = []
        self.error = error

    def produce(self, topic: str, **kwargs: Any) -> None:
        if self.error is not None:
            raise self.error
        self.produced.append({"topic": topic, **kwargs})

    def poll(self, timeout: float = 0) -> int:
        return 0

    def flush(self, timeout: float = 0) -> int:
        return 0

    def tickers(self) -> list[list[str]]:
        return [decode_watchlist(message["value"]) for message in self.produced]


@pytest.fixture
def producer(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Producer]:
    """Streaming switched on, with a fake producer behind the API's watchlist publisher."""
    fake = _Producer()
    monkeypatch.setattr(watchlist_topic, "_publisher", WatchlistPublisher(fake, WATCHLIST_TOPIC))
    watchlist_service._memory_watchlist.clear()
    yield fake
    watchlist_service._memory_watchlist.clear()


# --- message format -------------------------------------------------------------------------------


def test_the_watchlist_is_one_keyed_snapshot() -> None:
    key, value, headers = encode_watchlist(["AAPL", "MSFT"])

    assert key == b"watchlist"  # one key, so compaction keeps only the newest snapshot
    assert json.loads(value) == {"schema_version": 1, "tickers": ["AAPL", "MSFT"]}
    assert decode_watchlist(value) == ["AAPL", "MSFT"]
    assert decode_watchlist(b'{"schema_version":1,"tickers":[" aapl ",""]}') == ["AAPL"]
    assert ("content-type", b"application/json") in headers


@pytest.mark.parametrize(
    "value",
    [None, b"not json", b"[]", b'{"tickers":["AAPL"]}', b'{"schema_version":1,"tickers":"AAPL"}', b'{"schema_version":1,"tickers":[1]}'],
)
def test_unreadable_watchlists_are_rejected(value: bytes | None) -> None:
    with pytest.raises(DECODE_ERRORS):
        decode_watchlist(value)


def test_streamable_keeps_us_symbols_once_in_order() -> None:
    assert streamable(["msft", "BHP.AX", "BRK.B", "MSFT", " ", "aapl"]) == ["MSFT", "BRK.B", "AAPL"]


# --- reading --------------------------------------------------------------------------------------


class _Message:
    def __init__(self, value: bytes | None, offset: int) -> None:
        self._value, self._offset = value, offset

    def error(self) -> Any:
        return None

    def value(self) -> bytes | None:
        return self._value

    def offset(self) -> int:
        return self._offset


class _Reader:
    def __init__(self, values: list[bytes | None], low: int = 0) -> None:
        self.messages = [_Message(value, low + index) for index, value in enumerate(values)]
        self.watermarks = (low, low + len(values))
        self.assigned: list[tuple[str, int, int]] = []

    def get_watermark_offsets(self, partition: TopicPartition, timeout: float = 10) -> tuple[int, int]:
        return self.watermarks

    def assign(self, partitions: list[TopicPartition]) -> None:
        self.assigned = [(item.topic, item.partition, item.offset) for item in partitions]

    def consume(self, num_messages: int = 1, timeout: float = 1) -> list[_Message]:
        batch, self.messages = self.messages[:2], self.messages[2:]
        return batch


def test_read_latest_returns_the_newest_watchlist_even_an_empty_one() -> None:
    values = [encode_watchlist(["AAPL"])[1], b"garbage", encode_watchlist(["AAPL", "MSFT"])[1], encode_watchlist([])[1]]
    reader = _Reader(values, low=4)  # compaction already removed offsets 0-3

    assert read_latest(reader, WATCHLIST_TOPIC) == []
    assert reader.assigned == [(WATCHLIST_TOPIC, 0, 4)]


def test_read_latest_waits_out_a_topic_the_broker_does_not_know_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    reader = _Reader([encode_watchlist(["AAPL"])[1]])
    answers: list[Any] = [KafkaException(KafkaError(KafkaError.UNKNOWN_TOPIC_OR_PART)), reader.watermarks]

    def watermarks(partition: TopicPartition, timeout: float = 10) -> tuple[int, int]:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(reader, "get_watermark_offsets", watermarks)
    monkeypatch.setattr(watchlist_topic.time, "sleep", lambda seconds: None)

    assert read_latest(reader, WATCHLIST_TOPIC) == ["AAPL"]

    def denied(partition: TopicPartition, timeout: float = 10) -> tuple[int, int]:
        raise KafkaException(KafkaError(KafkaError.TOPIC_AUTHORIZATION_FAILED))

    monkeypatch.setattr(reader, "get_watermark_offsets", denied)
    with pytest.raises(KafkaException):  # other errors are not retried
        read_latest(reader, WATCHLIST_TOPIC)


def test_read_latest_skips_unreadable_messages_and_knows_when_nothing_was_published() -> None:
    assert read_latest(_Reader([encode_watchlist(["AAPL"])[1], b"garbage"]), WATCHLIST_TOPIC) == ["AAPL"]
    assert read_latest(_Reader([]), WATCHLIST_TOPIC) is None


# --- publishing -----------------------------------------------------------------------------------


def test_api_publishes_the_whole_watchlist_after_every_change(producer: _Producer) -> None:
    client = TestClient(app)

    client.post("/api/watchlist", json={"ticker": "nvda"})
    client.post("/api/watchlist", json={"ticker": "aapl"})
    client.put("/api/watchlist/NVDA", json={"ticker": "amd"})
    client.delete("/api/watchlist/AAPL")
    client.get("/api/watchlist")  # reads publish nothing

    assert producer.tickers() == [["NVDA"], ["NVDA", "AAPL"], ["AMD", "AAPL"], ["AMD"]]
    assert {message["topic"] for message in producer.produced} == {WATCHLIST_TOPIC}


def test_a_kafka_failure_does_not_fail_the_watchlist_change(producer: _Producer, monkeypatch: pytest.MonkeyPatch) -> None:
    producer.error = KafkaException("broker down")

    response = TestClient(app).post("/api/watchlist", json={"ticker": "nvda"})

    assert response.status_code == 201  # saved; the next change or API restart publishes it
    assert [item["ticker"] for item in watchlist_service.list_watchlist(None)] == ["NVDA"]


def test_publishing_is_a_no_op_when_streaming_is_off() -> None:
    assert watchlist_topic.get_publisher() is None  # conftest leaves KAFKA_BOOTSTRAP_SERVERS empty
    watchlist_topic.publish_watchlist(None)


def test_each_publish_reads_and_sends_under_one_lock() -> None:
    producer = _Producer()
    publisher = WatchlistPublisher(producer, WATCHLIST_TOPIC)
    inside = threading.Event()
    release = threading.Event()

    def slow_read() -> list[str]:
        inside.set()
        release.wait(5)
        return ["OLD"]

    first = threading.Thread(target=publisher.publish_current, args=(slow_read,))
    first.start()
    inside.wait(5)
    second = threading.Thread(target=publisher.publish_current, args=(lambda: ["NEW"],))
    second.start()
    second.join(0.2)
    assert second.is_alive()  # the later change waits for the earlier publish instead of overtaking it
    release.set()
    first.join(5)
    second.join(5)

    assert producer.tickers() == [["OLD"], ["NEW"]]  # so the newest read is always the last message


def test_api_startup_publishes_the_saved_watchlist(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as db:
        db.add_all([models.WatchlistItem(ticker="MSFT"), models.WatchlistItem(ticker="AAPL")])
        db.commit()
    created: list[str] = []
    monkeypatch.setattr(topics, "ensure_topics", lambda admin, specs: created.extend(spec.name for spec in specs) or [])
    producer = _Producer()

    monkeypatch.setattr(db_session, "SessionLocal", None)
    publish_at_startup(SETTINGS, WatchlistPublisher(producer, WATCHLIST_TOPIC))
    assert producer.produced == []  # no database: an empty in-memory list would stop the live stream

    monkeypatch.setattr(db_session, "SessionLocal", sessions)
    publish_at_startup(SETTINGS, WatchlistPublisher(producer, WATCHLIST_TOPIC))
    assert sorted(producer.tickers()[0]) == ["AAPL", "MSFT"]
    assert WATCHLIST_TOPIC in created
