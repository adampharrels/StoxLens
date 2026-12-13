"""Messages published to Kafka.

Key: the ticker. Kafka hashes the key to choose a partition, so every message for one ticker lands on the
same partition and consumers see that ticker's messages in order. Different tickers can be processed in
parallel.

Value: JSON with a schema_version. Consumers ignore fields they do not know, so a producer can add fields
without breaking them; a breaking change bumps the version, and consumers reject versions they cannot read.
"""

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime
from typing import Any

SCHEMA_VERSION = 1
CONTENT_TYPE = b"application/json"
Headers = list[tuple[str, bytes]]
EncodedMessage = tuple[bytes, bytes, Headers]


class UnsupportedSchemaError(ValueError):
    pass


@dataclass(frozen=True)
class BarEvent:
    ticker: str
    # Start of the minute in UTC, as Alpaca reports it (e.g. 2026-12-11T15:30:00Z).
    timestamp: str
    open: float
    high: float
    low: float
    close: float
    volume: int
    trade_count: int
    vwap: float
    source: str
    schema_version: int = SCHEMA_VERSION

    @property
    def event_id(self) -> str:
        # Natural key: one bar per ticker per minute. Consumers use it to make repeated deliveries harmless.
        return f"{self.ticker}:{self.timestamp}"


@dataclass(frozen=True)
class AlertEvent:
    ticker: str
    # The bar minute that triggered the alert.
    timestamp: str
    code: str
    label: str
    detail: str
    impact: int
    schema_version: int = SCHEMA_VERSION

    @property
    def alert_id(self) -> str:
        # Deterministic, so re-processing the same bar produces the same id and the alert store keeps one copy.
        return f"{self.ticker}:{self.timestamp}:{self.code}"


def bar_event_from_alpaca(bar: Mapping[str, Any]) -> BarEvent:
    """Build an event from a bar parsed by app.services.alpaca_stream.parse_alpaca_bar."""
    return BarEvent(
        ticker=str(bar["ticker"]).upper(),
        timestamp=str(bar["timestamp"]),
        open=float(bar["open"]),
        high=float(bar["high"]),
        low=float(bar["low"]),
        close=float(bar["close"]),
        volume=int(bar["volume"]),
        trade_count=int(bar.get("trade_count", 0)),
        vwap=float(bar.get("vwap", bar["close"])),
        source=str(bar.get("source", "alpaca")),
    )


def bar_message(event: BarEvent) -> dict[str, Any]:
    """The live chart's WebSocket message for a bar (same shape as the direct Alpaca stream)."""
    payload = asdict(event)
    payload.pop("schema_version")
    return {"type": "bar", **payload}


def parse_minute(timestamp: str) -> datetime:
    """Parse an event timestamp to a naive UTC datetime, matching how StoxLens stores times."""
    parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def format_minute(minute: datetime) -> str:
    return f"{minute.replace(tzinfo=None).isoformat(timespec='seconds')}Z"


def encode_bar(event: BarEvent) -> EncodedMessage:
    """Return the Kafka key, value and headers for a bar."""
    return _encode(event, event.ticker, event.event_id)


def encode_alert(alert: AlertEvent) -> EncodedMessage:
    return _encode(alert, alert.ticker, alert.alert_id)


def decode_bar(value: bytes | None) -> BarEvent:
    return _decode(BarEvent, value)


def decode_alert(value: bytes | None) -> AlertEvent:
    return _decode(AlertEvent, value)


def _encode(event: BarEvent | AlertEvent, key: str, event_id: str) -> EncodedMessage:
    value = json.dumps({**asdict(event), "event_id": event_id}, separators=(",", ":"), sort_keys=True)
    headers = [
        ("content-type", CONTENT_TYPE),
        ("schema-version", str(event.schema_version).encode()),
        ("event-id", event_id.encode()),
    ]
    return key.encode(), value.encode(), headers



def _decode[EventT: (BarEvent, AlertEvent)](cls: type[EventT], value: bytes | None) -> EventT:
    if value is None:
        raise ValueError("Message has no value.")
    payload = json.loads(value)
    if not isinstance(payload, dict):
        raise ValueError("Message value is not a JSON object.")
    version = int(payload.get("schema_version", 0))
    if version < 1 or version > SCHEMA_VERSION:
        raise UnsupportedSchemaError(f"Schema version {version} is not supported (max {SCHEMA_VERSION}).")
    known = {field.name for field in fields(cls)}
    return cls(**{name: item for name, item in payload.items() if name in known})
