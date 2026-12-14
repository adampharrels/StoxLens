"""Stream live minute bars from Alpaca into Kafka.

Run with: python -m app.streaming.ingestor

The ingestor holds the one Alpaca connection a free account allows, subscribes to every US ticker on the
watchlist (or STREAM_TICKERS), and publishes each bar to the bars topic keyed by ticker. If the connection
drops it reconnects with exponential backoff; authentication and subscription errors stop it, because
retrying cannot fix them. The ticker list is read at startup, so restart the ingestor after watchlist edits.
"""

import asyncio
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
    raw = override.split(",") if override and override.strip() else list(watchlist)
    tickers: list[str] = []
    for item in raw:
        ticker = item.strip().upper()
        if ticker and ticker not in tickers and _is_us_symbol(ticker):
            tickers.append(ticker)
    return tickers


def _is_us_symbol(ticker: str) -> bool:
    # Share classes use a one-letter suffix (BRK.B); exchange suffixes are longer (BHP.AX, TSCO.LON).
    if "." not in ticker:
        return True
    return len(ticker.rsplit(".", 1)[1]) == 1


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
) -> IngestStats:
    """Reconnect until stopped, backing off 1s, 2s, 4s... up to a minute while connections keep failing."""
    stats = IngestStats()
    backoff = 1.0
    while stop is None or not stop.is_set():
        stats.connections += 1
        published_before = stats.published
        try:
            await ingest_once(publisher, tickers, stream, stats)
        except (OSError, TimeoutError, WebSocketException) as exc:
            logger.warning("Alpaca connection lost: %s", exc)
        if stats.published > published_before:
            backoff = 1.0  # the connection worked, so the next drop starts the backoff again
        if stop is not None and stop.is_set():
            break
        logger.info("Reconnecting in %.0fs", backoff)
        await sleep(backoff)
        backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)
    return stats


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


async def _run_until_signalled(publisher: PublisherLike, tickers: Sequence[str]) -> IngestStats:
    task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    if task is not None:
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(signum, task.cancel)
    return await run_ingestor(publisher, tickers)


def main() -> int:
    from confluent_kafka import Producer
    from confluent_kafka.admin import AdminClient

    from app.streaming.config import kafka_settings
    from app.streaming.producer import BarPublisher, producer_config
    from app.streaming.topics import ensure_topics, topic_specs

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    load_env()
    settings = kafka_settings()
    if settings is None:
        logger.error("Set KAFKA_BOOTSTRAP_SERVERS to run the ingestor.")
        return 2

    tickers = stream_tickers(_watchlist_from_db(), os.getenv("STREAM_TICKERS"))
    if not tickers:
        logger.error("No US tickers to stream. Add some to the watchlist or set STREAM_TICKERS.")
        return 2

    created = ensure_topics(AdminClient({"bootstrap.servers": settings.bootstrap_servers}), topic_specs(settings))
    if created:
        logger.info("Created topics: %s", ", ".join(created))

    publisher = BarPublisher(Producer(producer_config(settings)), settings.bars_topic)
    logger.info("Streaming %s to %s", ", ".join(tickers), settings.bars_topic)
    exit_code = 0
    try:
        asyncio.run(_run_until_signalled(publisher, tickers))
    except asyncio.CancelledError:
        logger.info("Stopping")
    except FatalStreamError as exc:
        logger.error("Stopping: %s", exc)
        exit_code = 1
    finally:
        unconfirmed = publisher.flush()
        logger.info("Delivered %d bars, %d failed, %d unconfirmed", publisher.delivered, publisher.failed, unconfirmed)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
