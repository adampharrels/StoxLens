import os
from dataclasses import dataclass

# Topics: market data in, alerts out, a dead-letter topic for messages no consumer can read, and the
# watchlist, which tells the ingestor which tickers to stream.
BARS_TOPIC = "market.bars.1m"
ALERTS_TOPIC = "alerts.intraday"
DEAD_LETTER_TOPIC = "market.bars.dlq"
WATCHLIST_TOPIC = "watchlist.tickers"

# Consumer groups. Each group keeps its own offsets, so every group reads every bar independently.
BAR_STORE_GROUP = "bar-store"
ALERT_PROCESSOR_GROUP = "intraday-alerts"
ALERT_STORE_GROUP = "alert-store"
ARCHIVER_GROUP = "s3-archiver"

DEFAULT_BARS_PARTITIONS = 6


@dataclass(frozen=True)
class KafkaSettings:
    bootstrap_servers: str
    client_id: str = "stoxlens"
    bars_topic: str = BARS_TOPIC
    alerts_topic: str = ALERTS_TOPIC
    dead_letter_topic: str = DEAD_LETTER_TOPIC
    watchlist_topic: str = WATCHLIST_TOPIC
    # Partitions cap how many consumers in one group can read in parallel; six leaves room to scale out.
    bars_partitions: int = DEFAULT_BARS_PARTITIONS


def kafka_settings() -> KafkaSettings | None:
    """Return Kafka settings, or None when streaming is not configured."""
    servers = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "").strip()
    if not servers:
        return None
    return KafkaSettings(
        bootstrap_servers=servers,
        client_id=os.getenv("KAFKA_CLIENT_ID", "stoxlens").strip() or "stoxlens",
        bars_partitions=_positive_int("KAFKA_BARS_PARTITIONS", DEFAULT_BARS_PARTITIONS),
    )


def _positive_int(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    return value if value > 0 else default
