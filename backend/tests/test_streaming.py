import asyncio
import json
import os
import ssl
from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest
from confluent_kafka import KafkaError, KafkaException

from app.env import load_env
from app.services import alpaca_stream
from app.streaming import config, ingestor, replay, worker
from app.streaming.config import ALERTS_TOPIC, BARS_TOPIC, DEAD_LETTER_TOPIC, WATCHLIST_TOPIC, KafkaSettings, kafka_settings
from app.streaming.events import UnsupportedSchemaError, bar_event_from_alpaca, decode_bar, encode_bar
from app.streaming.ingestor import FatalStreamError, ingest_once, run_ingestor, stream_tickers
from app.streaming.producer import BarPublisher, producer_config
from app.streaming.topics import SEVEN_DAYS_MS, ensure_topics, topic_specs

SETTINGS = KafkaSettings(bootstrap_servers="kafka:9092")


def _alpaca_bar(ticker: str = "MSFT", minute: str = "2026-12-11T15:30:00Z", close: float = 410.5) -> dict[str, Any]:
    return {
        "type": "bar",
        "ticker": ticker,
        "timestamp": minute,
        "open": 410.0,
        "high": 411.0,
        "low": 409.5,
        "close": close,
        "volume": 12_000,
        "trade_count": 140,
        "vwap": 410.4,
        "source": "alpaca_iex",
    }


# --- message format -------------------------------------------------------------------------------


def test_bar_is_keyed_by_ticker_and_round_trips() -> None:
    event = bar_event_from_alpaca(_alpaca_bar())

    key, value, headers = encode_bar(event)

    assert key == b"MSFT"  # same key -> same partition -> per-ticker ordering
    assert decode_bar(value) == event
    assert json.loads(value)["event_id"] == "MSFT:2026-12-11T15:30:00Z"
    assert dict(headers) == {
        "content-type": b"application/json",
        "schema-version": b"1",
        "event-id": b"MSFT:2026-12-11T15:30:00Z",
    }


def test_consumers_ignore_new_fields_but_reject_unknown_schema_versions() -> None:
    _, value, _ = encode_bar(bar_event_from_alpaca(_alpaca_bar()))
    payload = json.loads(value)

    assert decode_bar(json.dumps({**payload, "added_later": True}).encode()).ticker == "MSFT"
    with pytest.raises(UnsupportedSchemaError, match="version 2"):
        decode_bar(json.dumps({**payload, "schema_version": 2}).encode())


# --- configuration and topics ---------------------------------------------------------------------


def test_streaming_is_off_until_bootstrap_servers_are_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KAFKA_BOOTSTRAP_SERVERS", raising=False)
    assert kafka_settings() is None

    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "localhost:9094")
    monkeypatch.setenv("KAFKA_BARS_PARTITIONS", "not-a-number")
    settings = kafka_settings()
    assert settings == KafkaSettings(bootstrap_servers="localhost:9094")
    assert settings.bars_topic == BARS_TOPIC


class _Future:
    def __init__(self, error: KafkaError | None = None) -> None:
        self._error = error

    def result(self) -> None:
        if self._error is not None:
            raise KafkaException(self._error)


class _Admin:
    def __init__(self, errors: dict[str, KafkaError]) -> None:
        self.errors = errors
        self.requested: list[Any] = []

    def create_topics(self, new_topics: list[Any], **kwargs: Any) -> dict[str, _Future]:
        self.requested = new_topics
        return {topic.topic: _Future(self.errors.get(topic.topic)) for topic in new_topics}


def test_ensure_topics_creates_missing_topics_and_skips_existing_ones() -> None:
    admin = _Admin({})
    assert ensure_topics(admin, topic_specs(SETTINGS)) == [BARS_TOPIC, ALERTS_TOPIC, DEAD_LETTER_TOPIC, WATCHLIST_TOPIC]
    bars, alerts, dead_letters, watchlist = admin.requested
    assert (bars.num_partitions, bars.replication_factor) == (6, 1)
    assert bars.config["retention.ms"] == str(SEVEN_DAYS_MS)
    assert alerts.num_partitions == 6  # same keys and partition count as bars
    assert dead_letters.num_partitions == 1
    assert (watchlist.num_partitions, watchlist.config) == (1, {"cleanup.policy": "compact"})

    already_there = _Admin({BARS_TOPIC: KafkaError(KafkaError.TOPIC_ALREADY_EXISTS)})
    assert ensure_topics(already_there, topic_specs(SETTINGS)) == [ALERTS_TOPIC, DEAD_LETTER_TOPIC, WATCHLIST_TOPIC]


def test_ensure_topics_surfaces_real_errors() -> None:
    admin = _Admin({BARS_TOPIC: KafkaError(KafkaError.TOPIC_AUTHORIZATION_FAILED)})

    with pytest.raises(KafkaException):
        ensure_topics(admin, topic_specs(SETTINGS))


# --- producer -------------------------------------------------------------------------------------


class _Producer:
    def __init__(self, fail_first_with_buffer_error: bool = False) -> None:
        self.produced: list[dict[str, Any]] = []
        self.polls: list[float] = []
        self._fail = fail_first_with_buffer_error

    def produce(self, topic: str, **kwargs: Any) -> None:
        if self._fail:
            self._fail = False
            raise BufferError("Local: Queue full")
        self.produced.append({"topic": topic, **kwargs})

    def poll(self, timeout: float = 0) -> int:
        self.polls.append(timeout)
        return 0

    def flush(self, timeout: float = 0) -> int:
        return 0


def test_producer_is_idempotent_and_waits_for_all_replicas() -> None:
    config = producer_config(SETTINGS)

    assert config["acks"] == "all"
    assert config["enable.idempotence"] is True
    assert config["client.id"] == "stoxlens-ingestor"


def test_publisher_sends_keyed_bars_and_counts_deliveries() -> None:
    producer = _Producer()
    publisher = BarPublisher(producer, BARS_TOPIC)

    publisher.publish(bar_event_from_alpaca(_alpaca_bar()))
    sent = producer.produced[0]
    sent["on_delivery"](None, object())
    sent["on_delivery"](KafkaError(KafkaError._MSG_TIMED_OUT), object())

    assert (sent["topic"], sent["key"]) == (BARS_TOPIC, b"MSFT")
    assert (publisher.delivered, publisher.failed) == (1, 1)
    assert producer.polls == [0]  # serves callbacks without blocking


def test_publisher_waits_for_queue_space_when_the_local_buffer_is_full() -> None:
    producer = _Producer(fail_first_with_buffer_error=True)

    BarPublisher(producer, BARS_TOPIC).publish(bar_event_from_alpaca(_alpaca_bar()))

    assert len(producer.produced) == 1
    assert producer.polls == [1, 0]


# --- ingestor -------------------------------------------------------------------------------------


class _Publisher:
    def __init__(self) -> None:
        self.events: list[Any] = []

    def publish(self, event: Any) -> None:
        self.events.append(event)


def _stream_of(*events: dict[str, Any]):
    async def stream(tickers: Sequence[str]) -> AsyncIterator[dict[str, Any]]:
        for event in events:
            yield event

    return stream


def test_stream_tickers_keeps_us_symbols_once_in_order() -> None:
    assert stream_tickers(["msft", "BHP.AX", "BRK.B", "MSFT", "TSCO.LON", "aapl"]) == ["MSFT", "BRK.B", "AAPL"]
    assert stream_tickers(["MSFT"], override=" nvda, amd ") == ["NVDA", "AMD"]


def test_ingest_once_publishes_bars_until_a_recoverable_error() -> None:
    publisher = _Publisher()
    stream = _stream_of(
        {"type": "status", "message": "Authenticated with Alpaca."},
        _alpaca_bar("MSFT"),
        _alpaca_bar("AAPL"),
        {"type": "error", "code": 406, "message": "Live data connection limit reached."},
        _alpaca_bar("NVDA"),  # never reached: the connection is over
    )

    published = asyncio.run(ingest_once(publisher, ["MSFT", "AAPL", "NVDA"], stream))

    assert published == 2
    assert [event.ticker for event in publisher.events] == ["MSFT", "AAPL"]


def test_ingest_once_stops_on_errors_reconnecting_cannot_fix() -> None:
    stream = _stream_of({"type": "error", "code": 401, "message": "Live data provider authentication failed."})

    with pytest.raises(FatalStreamError, match="authentication"):
        asyncio.run(ingest_once(_Publisher(), ["MSFT"], stream))


def test_reconnects_with_exponential_backoff_that_resets_after_a_working_connection() -> None:
    sleeps: list[float] = []
    stop = asyncio.Event()
    # Connections 1-3 fail immediately, 4 delivers a bar, 5 fails again.
    outcomes: list[Any] = [OSError("refused"), OSError("refused"), OSError("refused"), [_alpaca_bar()], OSError("refused")]

    async def stream(tickers: Sequence[str]) -> AsyncIterator[dict[str, Any]]:
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        for event in outcome:
            yield event

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if not outcomes:
            stop.set()

    stats = asyncio.run(run_ingestor(_Publisher(), ["MSFT"], stream=stream, sleep=fake_sleep, stop=stop))

    assert sleeps == [1, 2, 4, 1, 2]
    assert (stats.connections, stats.published) == (5, 1)


def test_bars_sent_before_a_connection_drops_count_and_reset_the_backoff() -> None:
    sleeps: list[float] = []
    stop = asyncio.Event()
    # Connections 1-2 fail; 3 delivers two bars and then drops with an error, as long-lived ones usually do.
    two_bars = [_alpaca_bar(), _alpaca_bar(minute="2026-12-11T15:31:00Z")]
    outcomes: list[Any] = [OSError("refused"), OSError("refused"), two_bars, OSError("refused")]

    async def stream(tickers: Sequence[str]) -> AsyncIterator[dict[str, Any]]:
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        for event in outcome:
            yield event
        raise OSError("connection reset")

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if not outcomes:
            stop.set()

    stats = asyncio.run(run_ingestor(_Publisher(), ["MSFT"], stream=stream, sleep=fake_sleep, stop=stop))

    assert sleeps == [1, 2, 1, 2]
    assert (stats.connections, stats.published) == (4, 2)


def test_a_watchlist_change_reconnects_at_once_with_the_new_tickers() -> None:
    connections: list[list[str]] = []
    sleeps: list[float] = []

    async def scenario() -> Any:
        stop = asyncio.Event()
        updates: asyncio.Queue[list[str]] = asyncio.Queue()

        async def stream(tickers: Sequence[str]) -> AsyncIterator[dict[str, Any]]:
            connections.append(list(tickers))
            yield _alpaca_bar(tickers[-1])
            if len(connections) == 2:
                stop.set()
                return
            updates.put_nowait(["msft", "BHP.AX"])  # a note was edited: the US tickers are the same
            updates.put_nowait(["MSFT", "AAPL"])  # AAPL was added
            await asyncio.Event().wait()  # an open connection waits for bars until it is closed

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        return await run_ingestor(_Publisher(), ["MSFT"], stream=stream, sleep=fake_sleep, stop=stop, updates=updates)

    stats = asyncio.run(scenario())

    assert connections == [["MSFT"], ["MSFT", "AAPL"]]  # one reconnect, for the change that mattered
    assert sleeps == []  # a watchlist change is not a failure, so no backoff
    assert (stats.connections, stats.published) == (2, 2)


def test_with_no_us_tickers_the_ingestor_waits_for_some() -> None:
    connections: list[list[str]] = []

    async def scenario() -> None:
        stop = asyncio.Event()
        updates: asyncio.Queue[list[str]] = asyncio.Queue()

        async def stream(tickers: Sequence[str]) -> AsyncIterator[dict[str, Any]]:
            connections.append(list(tickers))
            stop.set()
            yield _alpaca_bar(tickers[0])

        asyncio.get_running_loop().call_later(0.05, updates.put_nowait, ["NVDA"])
        await run_ingestor(_Publisher(), ["BHP.AX"], stream=stream, stop=stop, updates=updates)

    asyncio.run(scenario())
    assert connections == [["NVDA"]]
    # Without a watchlist to follow (STREAM_TICKERS), there is nothing to wait for.
    assert asyncio.run(run_ingestor(_Publisher(), [], stream=_stream_of())).connections == 0


# --- one Alpaca connection for many symbols -------------------------------------------------------


class _FakeAlpacaSocket:
    def __init__(self, messages: list[Any]) -> None:
        self.sent: list[dict[str, Any]] = []
        self.connect_kwargs: dict[str, Any] = {}
        self._messages = [json.dumps(message) for message in messages]

    async def __aenter__(self) -> "_FakeAlpacaSocket":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    async def recv(self) -> str:
        return self._messages.pop(0)

    def __aiter__(self) -> "_FakeAlpacaSocket":
        return self

    async def __anext__(self) -> str:
        if not self._messages:
            raise StopAsyncIteration
        return self._messages.pop(0)


def _raw_bar(symbol: str) -> dict[str, Any]:
    return {"T": "b", "S": symbol, "t": "2026-12-11T15:30:00Z", "o": 1, "h": 2, "l": 0.5, "c": 1.5, "v": 100}


def _collect(stream: AsyncIterator[dict[str, Any]]) -> list[dict[str, Any]]:
    async def run() -> list[dict[str, Any]]:
        return [event async for event in stream]

    return asyncio.run(run())


@pytest.fixture
def fake_alpaca(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ALPACA_API_KEY_ID", "key")
    monkeypatch.setenv("ALPACA_API_SECRET_KEY", "secret")
    monkeypatch.delenv("ALPACA_DATA_FEED", raising=False)
    monkeypatch.delenv("ALPACA_STREAM_URL", raising=False)

    def install(messages: list[Any]) -> _FakeAlpacaSocket:
        socket = _FakeAlpacaSocket(messages)

        def connect(url: str, **kwargs: Any) -> _FakeAlpacaSocket:
            socket.connect_kwargs = {"url": url, **kwargs}
            return socket

        monkeypatch.setattr(alpaca_stream.websockets, "connect", connect)
        return socket

    return install


def test_one_connection_subscribes_to_every_symbol(fake_alpaca) -> None:
    socket = fake_alpaca(
        [
            [{"T": "success", "msg": "authenticated"}],
            [_raw_bar("MSFT"), _raw_bar("AAPL"), _raw_bar("TSLA")],
        ]
    )

    events = _collect(alpaca_stream.stream_alpaca_events(["msft", "aapl"]))

    assert socket.sent[0] == {"action": "auth", "key": "key", "secret": "secret"}
    assert socket.sent[1] == {"action": "subscribe", "bars": ["MSFT", "AAPL"]}
    assert [event["ticker"] for event in events if event["type"] == "bar"] == ["MSFT", "AAPL"]  # TSLA not subscribed
    assert socket.connect_kwargs["url"] == "wss://stream.data.alpaca.markets/v2/iex"
    assert isinstance(socket.connect_kwargs["ssl"], ssl.SSLContext)


def test_single_ticker_chart_stream_keeps_its_messages(fake_alpaca) -> None:
    fake_alpaca([[{"T": "success", "msg": "authenticated"}], [_raw_bar("MSFT")]])

    events = _collect(alpaca_stream.stream_alpaca_bars("msft"))

    assert [event["message"] for event in events if event["type"] == "status"] == [
        "Connected to Alpaca iex stream.",
        "Authenticated with Alpaca.",
        "Subscribed to MSFT minute bars. Waiting for the next bar.",
    ]
    assert events[-1]["ticker"] == "MSFT"


def test_stream_reports_alpaca_errors_without_leaking_provider_text(fake_alpaca) -> None:
    fake_alpaca([[{"T": "error", "code": 406, "msg": "connection limit exceeded"}]])

    events = _collect(alpaca_stream.stream_alpaca_events(["MSFT"]))

    assert events[-1]["type"] == "error"
    assert events[-1]["code"] == 406
    assert "connection limit exceeded" not in events[-1]["message"]


def test_load_env_fills_missing_variables_without_overriding(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("STOXLENS_TEST_FROM_FILE=file\nSTOXLENS_TEST_ALREADY_SET=file\n")
    monkeypatch.setenv("STOXLENS_TEST_FROM_FILE", "placeholder")
    monkeypatch.delenv("STOXLENS_TEST_FROM_FILE")  # registered with monkeypatch, so it is removed again afterwards
    monkeypatch.setenv("STOXLENS_TEST_ALREADY_SET", "shell")

    load_env(env_file)

    assert os.environ["STOXLENS_TEST_FROM_FILE"] == "file"
    assert os.environ["STOXLENS_TEST_ALREADY_SET"] == "shell"


@pytest.mark.parametrize(
    ("entry_point", "settings_module"),
    [
        (lambda: ingestor.main(), config),
        (lambda: replay.main(["--group", "intraday-alerts", "--from-beginning"]), config),
        (
            lambda: worker.run_consumer_process(
                role="bar-store",
                group_id="bar-store",
                topic=lambda s: s.bars_topic,
                decode=decode_bar,
                build_handler=lambda s: lambda batch: None,
            ),
            worker,
        ),
    ],
    ids=["ingestor", "replay", "consumer"],
)
def test_worker_entry_points_load_env_before_reading_settings(monkeypatch, entry_point, settings_module):
    calls: list[str] = []
    for module in (ingestor, replay, worker):
        monkeypatch.setattr(module, "load_env", lambda: calls.append("load_env"))
    monkeypatch.setattr(settings_module, "kafka_settings", lambda: calls.append("kafka_settings"))

    assert entry_point() == 2  # no settings, so each exits before connecting
    assert calls == ["load_env", "kafka_settings"]


def test_alpaca_tls_uses_certifi_bundle_for_secure_urls_only() -> None:
    context = alpaca_stream.alpaca_ssl_context("wss://stream.data.alpaca.markets/v2/iex")

    assert context is not None
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname
    assert context.cert_store_stats()["x509_ca"] > 0  # CA certificates loaded even where Python ships none
    assert alpaca_stream.alpaca_ssl_context("ws://127.0.0.1:8765") is None
