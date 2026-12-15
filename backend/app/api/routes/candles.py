import asyncio
import os
import re

from fastapi import APIRouter, WebSocket
from starlette.concurrency import run_in_threadpool
from starlette.websockets import WebSocketDisconnect

from app.services.alpaca_stream import AlpacaStreamConfigError, stream_alpaca_bars
from app.streaming.events import BarEvent, bar_message, parse_minute
from app.streaming.gateway import BarHub, get_hub
from app.streaming.watchlist import is_us_symbol

router = APIRouter()

HISTORY_BARS = 60

TICKER_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,15}$")
DEFAULT_ALLOWED_ORIGINS = {
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:3001",
    "http://127.0.0.1:3001",
}
_active_streams_by_client: dict[str, int] = {}


def _allowed_origins() -> set[str]:
    configured = os.getenv("CORS_ORIGINS")
    if not configured:
        return DEFAULT_ALLOWED_ORIGINS
    return {origin.strip() for origin in configured.split(",") if origin.strip()}


def _live_connection_limit() -> int:
    try:
        return int(os.getenv("LIVE_CANDLE_CONNECTION_LIMIT", "2"))
    except ValueError:
        return 2


def _client_key(websocket: WebSocket) -> str:
    return websocket.client.host if websocket.client else "unknown"


@router.websocket("/candles")
async def websocket_candles(websocket: WebSocket) -> None:
    origin = websocket.headers.get("origin")
    if origin and origin not in _allowed_origins():
        await websocket.close(code=1008)
        return

    await websocket.accept()
    ticker = (websocket.query_params.get("ticker") or "").strip().upper()
    if not ticker or not TICKER_PATTERN.fullmatch(ticker):
        await websocket.send_json({"type": "error", "message": "Valid ticker query parameter is required"})
        await websocket.close(code=1008)
        return

    hub = get_hub()
    if hub is not None:
        await _stream_from_kafka(websocket, ticker, hub)
        return

    client_key = _client_key(websocket)
    active_count = _active_streams_by_client.get(client_key, 0)
    if active_count >= _live_connection_limit():
        await websocket.send_json(
            {
                "type": "error",
                "ticker": ticker,
                "message": "Live candle connection limit reached. Close another live chart tab and retry.",
            }
        )
        await websocket.close(code=1008)
        return

    _active_streams_by_client[client_key] = active_count + 1
    try:
        await websocket.send_json({"type": "status", "ticker": ticker, "message": "Connecting to Alpaca live bars."})
        async for candle in stream_alpaca_bars(ticker):
            await websocket.send_json(candle)
    except AlpacaStreamConfigError as exc:
        await websocket.send_json({"type": "error", "ticker": ticker, "message": str(exc)})
        await websocket.close(code=1008)
    except WebSocketDisconnect:
        return
    finally:
        remaining = _active_streams_by_client.get(client_key, 1) - 1
        if remaining <= 0:
            _active_streams_by_client.pop(client_key, None)
        else:
            _active_streams_by_client[client_key] = remaining


def _stored_history(ticker: str) -> list[BarEvent]:
    from app.db import session as db_session
    from app.streaming.stores import recent_bars

    if db_session.SessionLocal is None:
        return []
    with db_session.SessionLocal() as db:
        return recent_bars(db, ticker)


def _merge_history(stored: list[BarEvent], recent: list[BarEvent]) -> list[BarEvent]:
    """Stored bars plus bars the gateway has seen but the bar store may not have saved yet, one per minute."""
    by_minute = {parse_minute(bar.timestamp): bar for bar in [*stored, *recent]}
    return [by_minute[minute] for minute in sorted(by_minute)][-HISTORY_BARS:]


def _history_status(ticker: str, count: int, watchlist: frozenset[str] | None) -> str:
    if count:
        return f"Loaded {count} recent bars. Waiting for the next bar."
    # Say why there is nothing to show instead of waiting silently.
    if not is_us_symbol(ticker):
        return f"No live bars for {ticker}: the live stream comes from Alpaca, which only carries US-listed tickers."
    if watchlist is not None and ticker not in watchlist:
        return f"{ticker} is not on the watchlist, so the live stream does not carry it. Add it to stream its bars."
    if watchlist is None:
        return f"No bars for {ticker} yet. The live stream carries the US tickers on the watchlist."
    return f"No bars for {ticker} yet. New bars arrive each minute while the US market is open."


async def _stream_from_kafka(websocket: WebSocket, ticker: str, hub: BarHub) -> None:
    """Send recent history (Postgres plus the gateway's buffer), then live bars from Kafka, until the browser
    disconnects."""
    # No await between these two calls, so no bar can be dispatched in between: every bar is either in the
    # snapshot or arrives through the queue.
    queue = hub.subscribe(ticker)
    recent = hub.recent(ticker)
    # The browser never sends anything; this read finishes only when it disconnects.
    disconnected = asyncio.ensure_future(websocket.receive_text())
    try:
        await websocket.send_json({"type": "status", "ticker": ticker, "message": "Connected to the StoxLens live stream."})
        history = _merge_history(await run_in_threadpool(_stored_history, ticker), recent)
        for bar in history:
            await websocket.send_json(bar_message(bar))
        status = _history_status(ticker, len(history), hub.watchlist())
        await websocket.send_json({"type": "status", "ticker": ticker, "message": status})
        last_sent = parse_minute(history[-1].timestamp) if history else None
        while True:
            next_bar = asyncio.ensure_future(queue.get())
            done, _ = await asyncio.wait({next_bar, disconnected}, return_when=asyncio.FIRST_COMPLETED)
            if disconnected in done:
                next_bar.cancel()
                return
            bar = next_bar.result()
            minute = parse_minute(bar.timestamp)
            if last_sent is not None and minute <= last_sent:
                continue  # already sent as history (the bar store can be ahead of the gateway)
            await websocket.send_json(bar_message(bar))
            last_sent = minute
    except WebSocketDisconnect:
        return
    finally:
        hub.unsubscribe(ticker, queue)
        if not disconnected.done():
            disconnected.cancel()
