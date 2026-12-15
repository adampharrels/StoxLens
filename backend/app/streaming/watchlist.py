"""The watchlist topic: how the API tells the ingestor (and the live chart) which tickers to stream.

The API publishes the whole watchlist after every change and once at startup. Every message has the same
key, and the topic is compacted, so Kafka eventually keeps only the latest one. A reader that starts at the
beginning and reads to the end therefore finishes with the current watchlist, however old the topic is.

Why the whole list instead of one message per change: a snapshot carries the full state, so a publish that
failed (Kafka was down) is repaired by the next one, and readers never apply changes in the wrong order.
The database stays the source of truth; the topic is how the change travels.

Readers:
- the ingestor, which reconnects to Alpaca with the new tickers when the list changes;
- the live chart gateway, which uses it to tell a user why a ticker has no bars.
"""

import asyncio
import json
import logging
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from typing import Any, Protocol

from confluent_kafka import KafkaError, KafkaException, TopicPartition
from sqlalchemy.orm import Session

from app.streaming.config import KafkaSettings
from app.streaming.events import (
    CONTENT_TYPE,
    DECODE_ERRORS,
    SCHEMA_VERSION,
    EncodedMessage,
    check_schema_version,
)
from app.streaming.producer import ProducerLike, TopicPublisher

logger = logging.getLogger(__name__)

WATCHLIST_KEY = b"watchlist"


def is_us_symbol(ticker: str) -> bool:
    # Share classes use a one-letter suffix (BRK.B); exchange suffixes are longer (BHP.AX, TSCO.LON).
    if "." not in ticker:
        return True
    return len(ticker.rsplit(".", 1)[1]) == 1


def streamable(tickers: Iterable[str]) -> list[str]:
    """Tickers the live stream can carry: uppercase, in order, without duplicates. Alpaca only has US symbols."""
    result: list[str] = []
    for item in tickers:
        ticker = item.strip().upper()
        if ticker and ticker not in result and is_us_symbol(ticker):
            result.append(ticker)
    return result


def encode_watchlist(tickers: Sequence[str]) -> EncodedMessage:
    value = json.dumps({"schema_version": SCHEMA_VERSION, "tickers": list(tickers)}, separators=(",", ":"))
    headers = [("content-type", CONTENT_TYPE), ("schema-version", str(SCHEMA_VERSION).encode())]
    return WATCHLIST_KEY, value.encode(), headers


def decode_watchlist(value: bytes | None) -> list[str]:
    if value is None:
        raise ValueError("Message has no value.")
    payload = json.loads(value)
    if not isinstance(payload, dict):
        raise ValueError("Message value is not a JSON object.")
    check_schema_version(payload)
    tickers = payload.get("tickers")
    if not isinstance(tickers, list) or not all(isinstance(ticker, str) for ticker in tickers):
        raise ValueError(f"tickers must be a list of strings: {tickers!r}")
    return [ticker.strip().upper() for ticker in tickers if ticker.strip()]


# --- publishing (the API) -------------------------------------------------------------------------


class WatchlistPublisher:
    def __init__(self, producer: ProducerLike, topic: str) -> None:
        self._publisher = TopicPublisher(producer, topic, encode_watchlist)
        self._lock = threading.Lock()

    def publish_current(self, read_tickers: Callable[[], Sequence[str]]) -> None:
        """Read the watchlist and publish it.

        Reading and sending happen under one lock. A request that commits a change later also reads later and
        sends later, so the last snapshot in the topic always includes every committed change.
        """
        with self._lock:
            self._publisher.publish(read_tickers())

    def flush(self, timeout_seconds: float = 5) -> int:
        return self._publisher.flush(timeout_seconds)


_publisher: WatchlistPublisher | None = None


def get_publisher() -> WatchlistPublisher | None:
    return _publisher


def set_publisher(publisher: WatchlistPublisher | None) -> None:
    global _publisher
    _publisher = publisher


def publish_watchlist(db: Session | None) -> None:
    """Publish the current watchlist after a change. Does nothing when streaming is off.

    The change is already saved, so a Kafka failure is logged rather than failing the request; the next
    change or API restart publishes the full list again.
    """
    publisher = _publisher
    if publisher is None:
        return
    try:
        publisher.publish_current(lambda: _saved_tickers(db))
    except (KafkaException, BufferError) as exc:
        logger.warning("Could not publish the watchlist to Kafka: %s", exc)


def _saved_tickers(db: Session | None) -> list[str]:
    from app.services.watchlist import list_watchlist

    return [item["ticker"] for item in list_watchlist(db)]


def publish_at_startup(settings: KafkaSettings, publisher: WatchlistPublisher) -> None:
    """Create the topics if needed, then publish the saved watchlist, repairing any publish that failed earlier.

    Runs on a background thread, so a slow or missing Kafka does not hold up the API's startup. Skipped
    without a database: the in-memory watchlist starts empty, and publishing it would stop the live stream.
    """
    from confluent_kafka.admin import AdminClient

    from app.db import session as db_session
    from app.streaming.topics import ensure_topics, topic_specs

    try:
        ensure_topics(AdminClient({"bootstrap.servers": settings.bootstrap_servers}), topic_specs(settings))
        if db_session.SessionLocal is None:
            logger.info("No database, so the watchlist topic is left as it is")
            return
        with db_session.SessionLocal() as db:
            publisher.publish_current(lambda: _saved_tickers(db))
    except Exception as exc:
        logger.warning("Could not publish the watchlist to Kafka at startup: %s", exc)


# --- reading (the ingestor) -----------------------------------------------------------------------


class WatchlistConsumer(Protocol):
    def get_watermark_offsets(self, *args: Any, **kwargs: Any) -> tuple[int, int]: ...

    def assign(self, *args: Any, **kwargs: Any) -> None: ...

    def consume(self, *args: Any, **kwargs: Any) -> list[Any]: ...


def watchlist_consumer_config(settings: KafkaSettings, role: str) -> dict[str, str | bool]:
    return {
        "bootstrap.servers": settings.bootstrap_servers,
        # Required by the client, but unused: readers assign the partition themselves and never commit.
        "group.id": f"{settings.client_id}-{role}",
        "client.id": f"{settings.client_id}-{role}",
        "enable.auto.commit": False,
    }


def read_latest(consumer: WatchlistConsumer, topic: str, *, timeout: float = 10, max_idle_polls: int = 5) -> list[str] | None:
    """Read the topic from the beginning to its current end; return the newest watchlist, or None if there is none.

    The consumer is left positioned after it, so `follow` can carry on from there.
    """
    low, high = _watermarks(consumer, topic, timeout)
    consumer.assign([TopicPartition(topic, 0, low)])
    latest: list[str] | None = None
    idle_polls = 0
    while high > low and idle_polls < max_idle_polls:
        messages = consumer.consume(num_messages=100, timeout=1.0)
        idle_polls = 0 if messages else idle_polls + 1
        for message in messages:
            if message.error() is not None:
                continue
            decoded = _decode_or_none(message)
            if decoded is not None:  # an empty list is a real watchlist, not "nothing yet"
                latest = decoded
            if message.offset() >= high - 1:
                return latest
    return latest


def _watermarks(consumer: WatchlistConsumer, topic: str, timeout: float) -> tuple[int, int]:
    """The partition's first and next offsets, waiting out a topic that was created a moment ago.

    On a first run the topic is created just before this, and the broker can briefly answer "unknown topic".
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            return consumer.get_watermark_offsets(TopicPartition(topic, 0), timeout=timeout)
        except KafkaException as exc:
            error = exc.args[0] if exc.args else None
            unknown = isinstance(error, KafkaError) and error.code() == KafkaError.UNKNOWN_TOPIC_OR_PART
            if not unknown or time.monotonic() >= deadline:
                raise
            time.sleep(0.5)


async def follow(consumer: WatchlistConsumer, updates: asyncio.Queue[list[str]], stop: asyncio.Event) -> None:
    """Put each new watchlist on `updates` until `stop` is set. Call after read_latest, with the same consumer."""
    try:
        while not stop.is_set():
            # consume() blocks, so it runs on a worker thread; the one-second timeout keeps `stop` responsive.
            messages = await asyncio.to_thread(consumer.consume, num_messages=100, timeout=1.0)
            for message in messages:
                if message.error() is not None:
                    continue
                tickers = _decode_or_none(message)
                if tickers is not None:
                    updates.put_nowait(tickers)
    except Exception:
        logger.exception("Stopped following the watchlist; restart the ingestor to pick up changes")
        raise


def _decode_or_none(message: Any) -> list[str] | None:
    try:
        return decode_watchlist(message.value())
    except DECODE_ERRORS as exc:
        logger.warning("Skipping unreadable watchlist message at offset %s: %s", message.offset(), exc)
        return None
