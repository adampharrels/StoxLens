"""Stream live minute bars from Alpaca into Kafka.

Run with: python -m app.streaming.ingestor

The ingestor holds the one Alpaca connection a free account allows, subscribes to every US ticker on the
watchlist, and publishes each bar to the bars topic keyed by ticker. If the connection drops it reconnects
with exponential backoff; authentication and subscription errors stop it, because retrying cannot fix them.

It follows the watchlist topic (see app.streaming.watchlist): when the API publishes a list with different
US tickers, it closes the Alpaca connection and opens one for the new list straight away. Set
STREAM_TICKERS to pin a fixed list instead (e.g. FAKEPACA on Alpaca's test feed); watchlist changes are then
ignored.
"""

import asyncio
import contextlib
import logging
import os
import signal
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from websockets.exceptions import WebSocketException

from app.env import load_env
from app.services.alpaca_stream import stream_alpaca_events
from app.streaming.events import BarEvent, bar_event_from_alpaca
from app.streaming.watchlist import WatchlistConsumer, follow, read_latest, streamable

logger = logging.getLogger(__name__)

FATAL_ALPACA_CODES = {401, 402, 403}
MAX_BACKOFF_SECONDS = 60.0
StreamFactory = Callable[[Sequence[str]], AsyncIterator[dict[str, Any]]]


class FatalStreamError(RuntimeError):
    """An error reconnecting cannot fix, such as rejected credentials."""


class PublisherLike(Protocol):
    def publish(self, event: BarEvent) -> None: ...


@dataclass
class IngestStats:
    published: int = 0
    connections: int = 0


def stream_tickers(watchlist: Iterable[str], override: str | None = None) -> list[str]:
    """Tickers to subscribe to, in order and without duplicates. Alpaca only carries US-listed symbols."""
    return streamable(override.split(",") if override and override.strip() else watchlist)


async def ingest_once(
    publisher: PublisherLike, tickers: Sequence[str], stream: StreamFactory, stats: IngestStats | None = None
) -> int:
    """Consume one Alpaca connection until it ends; return the number of bars published.

    `stats` is updated as each bar is published, so the count survives a connection that drops with an error.
    """
    published = 0
    async for event in stream(tickers):
        kind = event.get("type")
        if kind == "bar":
            publisher.publish(bar_event_from_alpaca(event))
            published += 1
            if stats is not None:
                stats.published += 1
        elif kind == "error":
            if event.get("code") in FATAL_ALPACA_CODES:
                raise FatalStreamError(str(event.get("message")))
            logger.warning("Alpaca stream error: %s", event.get("message"))
            return published
        else:
            logger.info("%s", event.get("message"))
    return published


async def run_ingestor(
    publisher: PublisherLike,
    tickers: Sequence[str],
    *,
    stream: StreamFactory = stream_alpaca_events,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    stop: asyncio.Event | None = None,
    updates: asyncio.Queue[list[str]] | None = None,
) -> IngestStats:
    """Reconnect until stopped, backing off 1s, 2s, 4s... up to a minute while connections keep failing.

    `updates` carries new watchlists. One that changes the US tickers ends the current connection, and the
    next one opens at once for the new list. With no US tickers, the ingestor waits for a watchlist that has
    some (or returns, if there are no updates to wait for).
    """
    stats = IngestStats()
    current = streamable(tickers)
    backoff = 1.0
    while stop is None or not stop.is_set():
        current = _latest(updates, current)
        if not current:
            if updates is None:
                break
            logger.info("No US tickers on the watchlist; waiting for one to be added")
            current = streamable(await updates.get())
            continue
        stats.connections += 1
        published_before = stats.published
        changed: list[str] | None = None
        try:
            changed = await _ingest_until_changed(publisher, current, stream, stats, updates)
        except (OSError, TimeoutError, WebSocketException) as exc:
            logger.warning("Alpaca connection lost: %s", exc)
        if changed is not None:
            logger.info("Watchlist changed; now streaming %s", ", ".join(changed) or "nothing")
            current = changed
            backoff = 1.0
            continue
        if stats.published > published_before:
            backoff = 1.0  # the connection worked, so the next drop starts the backoff again
        if stop is not None and stop.is_set():
            break
        logger.info("Reconnecting in %.0fs", backoff)
        await sleep(backoff)
        backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)
    return stats


async def _ingest_until_changed(
    publisher: PublisherLike,
    tickers: list[str],
    stream: StreamFactory,
    stats: IngestStats,
    updates: asyncio.Queue[list[str]] | None,
) -> list[str] | None:
    """Run one connection. Return the new tickers if the watchlist changed them first, or None when it ended."""
    if updates is None:
        await ingest_once(publisher, tickers, stream, stats)
        return None
    connection = asyncio.ensure_future(ingest_once(publisher, tickers, stream, stats))
    update: asyncio.Future[list[str]] | None = None
    try:
        while True:
            update = asyncio.ensure_future(updates.get())
            done, _ = await asyncio.wait({connection, update}, return_when=asyncio.FIRST_COMPLETED)
            if update in done:
                changed = streamable(update.result())
                if changed != tickers:
                    return changed  # the finally block closes the old connection
                if connection not in done:
                    continue  # same tickers (e.g. only a note was edited): keep the connection
            connection.result()  # re-raises whatever ended the connection
            return None
    finally:
        # Cancelling a pending queue read loses nothing: the item stays queued for the next read.
        for task in (connection, update):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task


def _latest(updates: asyncio.Queue[list[str]] | None, current: list[str]) -> list[str]:
    """Skip to the newest watchlist that arrived while no connection was open (e.g. during a backoff)."""
    while updates is not None and not updates.empty():
        current = streamable(updates.get_nowait())
    return current


def _watchlist_from_db() -> list[str]:
    from app.db import session as db_session
    from app.services.watchlist import list_watchlist

    db_session.init_db()
    db = db_session.SessionLocal() if db_session.SessionLocal else None
    try:
        return [str(item["ticker"]) for item in list_watchlist(db)]
    finally:
        if db is not None:
            db.close()


async def _run_until_signalled(
    publisher: PublisherLike, tickers: Sequence[str], watchlist: WatchlistConsumer | None
) -> IngestStats:
    task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    if task is not None:
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(signum, task.cancel)
    if watchlist is None:
        return await run_ingestor(publisher, tickers)
    updates: asyncio.Queue[list[str]] = asyncio.Queue()
    stop_following = asyncio.Event()
    follower = asyncio.create_task(follow(watchlist, updates, stop_following))
    try:
        return await run_ingestor(publisher, tickers, updates=updates)
    finally:
        stop_following.set()
        await asyncio.gather(follower, return_exceptions=True)  # its last read ends within a second


def main() -> int:
    from confluent_kafka import Consumer, Producer
    from confluent_kafka.admin import AdminClient

    from app.streaming.config import kafka_settings
    from app.streaming.producer import BarPublisher, producer_config
    from app.streaming.topics import ensure_topics, topic_specs
    from app.streaming.watchlist import watchlist_consumer_config

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    load_env()
    settings = kafka_settings()
    if settings is None:
        logger.error("Set KAFKA_BOOTSTRAP_SERVERS to run the ingestor.")
        return 2

    created = ensure_topics(AdminClient({"bootstrap.servers": settings.bootstrap_servers}), topic_specs(settings))
    if created:
        logger.info("Created topics: %s", ", ".join(created))

    override = os.getenv("STREAM_TICKERS", "")
    watchlist: Consumer | None = None
    if override.strip():
        tickers = stream_tickers([], override)
        logger.info("STREAM_TICKERS is set, so watchlist changes are ignored")
        if not tickers:
            logger.error("STREAM_TICKERS has no US tickers.")
            return 2
    else:
        watchlist = Consumer(watchlist_consumer_config(settings, "ingestor-watchlist"))
        latest = read_latest(watchlist, settings.watchlist_topic)
        # Nothing published yet (the API has not run with Kafka): start from the saved watchlist.
        tickers = stream_tickers(latest if latest is not None else _watchlist_from_db())

    publisher = BarPublisher(Producer(producer_config(settings)), settings.bars_topic)
    logger.info("Streaming %s to %s", ", ".join(tickers) or "nothing yet", settings.bars_topic)
    exit_code = 0
    try:
        asyncio.run(_run_until_signalled(publisher, tickers, watchlist))
    except asyncio.CancelledError:
        logger.info("Stopping")
    except FatalStreamError as exc:
        logger.error("Stopping: %s", exc)
        exit_code = 1
    finally:
        if watchlist is not None:
            watchlist.close()
        unconfirmed = publisher.flush()
        logger.info("Delivered %d bars, %d failed, %d unconfirmed", publisher.delivered, publisher.failed, unconfirmed)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
