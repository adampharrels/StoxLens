"""Fan live bars from Kafka out to the browser WebSockets of the live chart.

One Kafka consumer per web-server process reads every partition of the bars topic and hands each bar to
the chart tabs watching that ticker. It reads from the newest message and never commits offsets: a live
chart has nothing to resume, and a tab's history comes from the bar store (Postgres) instead.

It assigns partitions directly rather than joining a consumer group, because every web-server process
needs every bar; in a group, Kafka would split the partitions between processes.

It also reads the watchlist topic from the beginning, so the chart can say why a ticker has no bars (not
on the watchlist, or not a US ticker) instead of waiting silently.

confluent-kafka's poll is blocking, so the consumer runs on a background thread and passes bars to the
asyncio event loop with call_soon_threadsafe.
"""

import asyncio
import logging
import threading
from collections import deque
from collections.abc import Callable
from typing import Any, Protocol

from confluent_kafka import OFFSET_BEGINNING, OFFSET_END, TopicPartition

from app.streaming.config import KafkaSettings
from app.streaming.events import DECODE_ERRORS, BarEvent, decode_bar
from app.streaming.watchlist import decode_watchlist

logger = logging.getLogger(__name__)


class HubConsumer(Protocol):
    def list_topics(self, *args: Any, **kwargs: Any) -> Any: ...

    def assign(self, *args: Any, **kwargs: Any) -> None: ...

    def consume(self, *args: Any, **kwargs: Any) -> list[Any]: ...

    def close(self) -> None: ...


def gateway_consumer_config(settings: KafkaSettings) -> dict[str, str | bool]:
    return {
        "bootstrap.servers": settings.bootstrap_servers,
        # Required by the client, but unused: the gateway assigns partitions itself and never commits.
        "group.id": f"{settings.client_id}-gateway",
        "client.id": f"{settings.client_id}-gateway",
        "enable.auto.commit": False,
    }


class BarHub:
    def __init__(
        self,
        consumer_factory: Callable[[], HubConsumer],
        topic: str,
        *,
        watchlist_topic: str | None = None,
        queue_size: int = 200,
        recent_size: int = 60,
    ) -> None:
        self._consumer_factory = consumer_factory
        self._topic = topic
        self._watchlist_topic = watchlist_topic
        # The newest watchlist seen, or None until one is read (or with no watchlist topic).
        self._watchlist: frozenset[str] | None = None
        self._queue_size = queue_size
        self._subscribers: dict[str, set[asyncio.Queue[BarEvent]]] = {}
        # The last bars dispatched per ticker. The bar store saves bars a little after the gateway sees them,
        # so a tab that opens in between gets these from here rather than missing them.
        self._recent: dict[str, deque[BarEvent]] = {}
        self._recent_size = recent_size
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def subscribe(self, ticker: str) -> asyncio.Queue[BarEvent]:
        queue: asyncio.Queue[BarEvent] = asyncio.Queue(maxsize=self._queue_size)
        self._subscribers.setdefault(ticker.upper(), set()).add(queue)
        return queue

    def recent(self, ticker: str) -> list[BarEvent]:
        """Bars already dispatched for a ticker, oldest first. Runs on the event loop, like dispatch."""
        return list(self._recent.get(ticker.upper(), ()))

    def watchlist(self) -> frozenset[str] | None:
        """Tickers on the watchlist, or None if not known yet. Runs on the event loop, like dispatch."""
        return self._watchlist

    def set_watchlist(self, tickers: list[str]) -> None:
        self._watchlist = frozenset(tickers)

    def unsubscribe(self, ticker: str, queue: asyncio.Queue[BarEvent]) -> None:
        queues = self._subscribers.get(ticker.upper())
        if queues is None:
            return
        queues.discard(queue)
        if not queues:
            self._subscribers.pop(ticker.upper(), None)

    def dispatch(self, bar: BarEvent) -> None:
        """Deliver a bar to every subscriber of its ticker. Runs on the event loop."""
        self._recent.setdefault(bar.ticker, deque(maxlen=self._recent_size)).append(bar)
        for queue in self._subscribers.get(bar.ticker, set()):
            if queue.full():
                # A slow tab drops its oldest bar instead of making the whole hub wait for it.
                queue.get_nowait()
            queue.put_nowait(bar)

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="kafka-bar-hub", daemon=True)
        self._thread.start()

    async def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            await asyncio.to_thread(self._thread.join, 5)
            self._thread = None

    def _run(self) -> None:
        consumer = self._consumer_factory()
        try:
            partitions = self._wait_for_partitions(consumer, self._topic)
            if partitions is None:
                return
            assignment = [TopicPartition(self._topic, partition, OFFSET_END) for partition in partitions]
            # Topics are created together, so this is normally there already. If not, carry on without it:
            # live bars matter more than the explanation for missing ones.
            if self._watchlist_topic is not None and self._wait_for_partitions(consumer, self._watchlist_topic, attempts=3):
                assignment.append(TopicPartition(self._watchlist_topic, 0, OFFSET_BEGINNING))
            elif self._watchlist_topic is not None:
                logger.warning("No %s topic; the live chart will not know the watchlist", self._watchlist_topic)
            consumer.assign(assignment)
            logger.info("Live chart gateway reading %d partitions of %s", len(partitions), self._topic)
            while not self._stop.is_set():
                for message in consumer.consume(num_messages=100, timeout=0.5):
                    if message.error() is not None:
                        continue
                    if message.topic() == self._watchlist_topic:
                        self._receive_watchlist(message)
                        continue
                    try:
                        bar = decode_bar(message.value())
                    except DECODE_ERRORS:
                        continue  # the bar store dead-letters these; the chart just skips them
                    if self._loop is not None:
                        self._loop.call_soon_threadsafe(self.dispatch, bar)
        except Exception:
            logger.exception("Live chart gateway stopped unexpectedly")
        finally:
            consumer.close()

    def _receive_watchlist(self, message: Any) -> None:
        try:
            tickers = decode_watchlist(message.value())
        except DECODE_ERRORS:
            return
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self.set_watchlist, tickers)

    def _wait_for_partitions(self, consumer: HubConsumer, name: str, *, attempts: int | None = None) -> list[int] | None:
        # The web server can start before the topics exist (the ingestor or API creates them), so keep checking.
        while not self._stop.is_set() and (attempts is None or attempts > 0):
            if attempts is not None:
                attempts -= 1
            try:
                topic = consumer.list_topics(name, timeout=5).topics.get(name)
                if topic is not None and topic.error is None and topic.partitions:
                    return sorted(topic.partitions)
            except Exception as exc:
                logger.warning("Waiting for Kafka: %s", exc)
            self._stop.wait(5)
        return None


_hub: BarHub | None = None


def get_hub() -> BarHub | None:
    return _hub


def set_hub(hub: BarHub | None) -> None:
    global _hub
    _hub = hub
