"""Archive every bar to Amazon S3 as Parquet, keeping history Kafka deletes after 7 days.

The archiver is one more consumer group (s3-archiver) on the bars topic, so adding it changed nothing upstream.
It differs from the other consumers in two ways:

- It buffers. One bar per ticker per minute would make thousands of tiny objects, which are slow and costly to
  query, so each partition's bars are held until the buffer is old enough (ARCHIVE_FLUSH_SECONDS) or large
  enough (ARCHIVE_MAX_RECORDS), then written as one Parquet file per UTC day.
- It commits per partition, and only after that partition's files are in S3. A crash before the upload leaves
  the offset where it was, so the bars are read again.

A file, once written, is never replaced by different rows. Its name comes from the data: the day, the partition
and the first and last offset it holds (bars/date=<day>/p<partition>-<first>-<last>.parquet), so the same name
always means the same rows. That matters because S3 cannot tell which consumer owns a partition: an upload
from a member that has just lost its partition can land after the new owner's files, and with a name that
only held the first offset it could replace a larger file whose offsets were already committed.

The price is overlap. A crash or rebalance between an upload and its commit means the bars are read again
and archived again in a file with a different range. Every row carries its Kafka partition and offset, so
queries drop the repeats (README: Archiving To Amazon S3).
"""

import io
import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date
from typing import Any, Protocol

import pyarrow as pa
import pyarrow.parquet as pq
from confluent_kafka import KafkaException, TopicPartition

from app.streaming.config import ARCHIVER_GROUP
from app.streaming.consumer import POISON_ERRORS, ConsumerLike, DeadLetterQueue, commit_offsets
from app.streaming.events import BarEvent, decode_bar, parse_minute

logger = logging.getLogger(__name__)

DEFAULT_PREFIX = "stoxlens"
DEFAULT_FLUSH_SECONDS = 600.0
DEFAULT_MAX_RECORDS = 10_000

BAR_SCHEMA = pa.schema(
    [
        ("ticker", pa.string()),
        ("minute", pa.timestamp("ms", tz="UTC")),
        ("open", pa.float64()),
        ("high", pa.float64()),
        ("low", pa.float64()),
        ("close", pa.float64()),
        ("volume", pa.int64()),
        ("trade_count", pa.int64()),
        ("vwap", pa.float64()),
        ("source", pa.string()),
        ("event_id", pa.string()),
        ("kafka_partition", pa.int32()),
        ("kafka_offset", pa.int64()),
    ]
)


@dataclass(frozen=True)
class ArchiveSettings:
    bucket: str
    prefix: str = DEFAULT_PREFIX
    flush_seconds: float = DEFAULT_FLUSH_SECONDS
    max_records: int = DEFAULT_MAX_RECORDS


def archive_settings() -> ArchiveSettings | None:
    """Return archive settings, or None when ARCHIVE_S3_BUCKET is not set."""
    bucket = os.getenv("ARCHIVE_S3_BUCKET", "").strip()
    if not bucket:
        return None
    prefix = os.getenv("ARCHIVE_S3_PREFIX", DEFAULT_PREFIX).strip().strip("/") or DEFAULT_PREFIX
    return ArchiveSettings(
        bucket=bucket,
        prefix=prefix,
        flush_seconds=_positive("ARCHIVE_FLUSH_SECONDS", DEFAULT_FLUSH_SECONDS, float),
        max_records=int(_positive("ARCHIVE_MAX_RECORDS", DEFAULT_MAX_RECORDS, int)),
    )


def _positive(name: str, default: float, parse: Callable[[str], float]) -> float:
    try:
        value = parse(os.getenv(name, str(default)))
    except ValueError:
        return default
    return value if value > 0 else default


class ObjectStore(Protocol):
    """The one S3 call the archiver needs; boto3's S3 client satisfies it."""

    def put_object(self, **kwargs: Any) -> Any: ...


def object_key(prefix: str, day: date, partition: int, first_offset: int, last_offset: int) -> str:
    # Hive-style date=... folders let Athena or DuckDB read only the days a query asks for.
    return f"{prefix}/bars/date={day.isoformat()}/p{partition:03d}-{first_offset:020d}-{last_offset:020d}.parquet"


def to_parquet(partition: int, rows: list[tuple[int, BarEvent]]) -> bytes:
    """Encode (offset, bar) rows from one partition as a Parquet file."""
    columns: dict[str, list[Any]] = {name: [] for name in BAR_SCHEMA.names}
    for offset, bar in rows:
        columns["ticker"].append(bar.ticker)
        columns["minute"].append(parse_minute(bar.timestamp).replace(tzinfo=UTC))
        columns["open"].append(bar.open)
        columns["high"].append(bar.high)
        columns["low"].append(bar.low)
        columns["close"].append(bar.close)
        columns["volume"].append(bar.volume)
        columns["trade_count"].append(bar.trade_count)
        columns["vwap"].append(bar.vwap)
        columns["source"].append(bar.source)
        columns["event_id"].append(bar.event_id)
        columns["kafka_partition"].append(partition)
        columns["kafka_offset"].append(offset)
    buffer = io.BytesIO()
    pq.write_table(pa.table(columns, schema=BAR_SCHEMA), buffer, compression="zstd")
    return buffer.getvalue()


@dataclass
class _PartitionBuffer:
    opened_at: float
    next_offset: int = 0  # offset to commit once this buffer is archived: one past the last message read
    rows: list[tuple[int, BarEvent]] = field(default_factory=list)
    dead_lettered: int = 0


@dataclass
class ArchiveStats:
    files: int = 0
    bars: int = 0
    dead_lettered: int = 0


class S3Archiver:
    def __init__(
        self,
        consumer: ConsumerLike,
        topic: str,
        store: ObjectStore,
        settings: ArchiveSettings,
        dlq: DeadLetterQueue,
        *,
        clock: Callable[[], float] = time.monotonic,
        batch_size: int = 500,
        poll_timeout_seconds: float = 1.0,
    ) -> None:
        self._consumer = consumer
        self._topic = topic
        self._store = store
        self._settings = settings
        self._dlq = dlq
        self._clock = clock
        self._batch_size = batch_size
        self._poll_timeout = poll_timeout_seconds
        self._buffers: dict[int, _PartitionBuffer] = {}
        self.stats = ArchiveStats()

    def run(self, stop: threading.Event) -> ArchiveStats:
        # Partitions that leave this member drop their buffers unsaved and uncommitted; the new owner re-reads
        # them from the last commit.
        self._consumer.subscribe([self._topic], on_revoke=self._drop, on_lost=self._drop)
        try:
            while not stop.is_set():
                for message in self._consumer.consume(num_messages=self._batch_size, timeout=self._poll_timeout):
                    self._add(message)
                self._flush(due_only=True)
            # A clean stop archives what is buffered, so nothing waits for the next start.
            self._flush(due_only=False)
        finally:
            self._consumer.close()
        return self.stats

    def _add(self, message: Any) -> None:
        error = message.error()
        if error is not None:
            if error.fatal():
                raise KafkaException(error)
            logger.warning("Consumer error: %s", error)
            return
        partition, offset = message.partition(), message.offset()
        buffer = self._buffers.get(partition)
        if buffer is None:
            buffer = self._buffers[partition] = _PartitionBuffer(opened_at=self._clock())
        try:
            buffer.rows.append((offset, decode_bar(message.value())))
        except POISON_ERRORS as exc:
            logger.warning("Dead-lettering %s/%s/%s: %s", message.topic(), partition, offset, exc)
            self._dlq.send(message, f"{type(exc).__name__}: {exc}")
            buffer.dead_lettered += 1
        buffer.next_offset = offset + 1

    def _flush(self, *, due_only: bool) -> None:
        now = self._clock()
        for partition, buffer in list(self._buffers.items()):
            due = len(buffer.rows) >= self._settings.max_records or now - buffer.opened_at >= self._settings.flush_seconds
            if due_only and not due:
                continue
            self._upload(partition, buffer.rows)
            # Skipping a poison message is only safe once its dead-letter copy is stored.
            if buffer.dead_lettered and not self._dlq.confirm():
                raise RuntimeError("Dead-letter writes were not confirmed; not committing this partition.")
            commit_offsets(self._consumer, [TopicPartition(self._topic, partition, buffer.next_offset)])
            self.stats.dead_lettered += buffer.dead_lettered
            del self._buffers[partition]

    def _upload(self, partition: int, rows: list[tuple[int, BarEvent]]) -> None:
        by_day: dict[date, list[tuple[int, BarEvent]]] = {}
        for offset, bar in rows:
            by_day.setdefault(parse_minute(bar.timestamp).date(), []).append((offset, bar))
        for day, day_rows in by_day.items():
            key = object_key(self._settings.prefix, day, partition, day_rows[0][0], day_rows[-1][0])
            self._store.put_object(Bucket=self._settings.bucket, Key=key, Body=to_parquet(partition, day_rows))
            logger.info("Archived %d bars to s3://%s/%s", len(day_rows), self._settings.bucket, key)
            self.stats.files += 1
            self.stats.bars += len(day_rows)

    def _drop(self, _consumer: Any, partitions: list[TopicPartition]) -> None:
        for item in partitions:
            if self._buffers.pop(item.partition, None) is not None:
                logger.info("Partition %d moved away; its unsaved bars will be re-read by the new owner", item.partition)


def main() -> int:
    from confluent_kafka import Consumer, Producer
    from confluent_kafka.admin import AdminClient

    from app.env import load_env
    from app.streaming.config import kafka_settings
    from app.streaming.consumer import consumer_config, stop_on_signals
    from app.streaming.producer import producer_config
    from app.streaming.topics import ensure_topics, topic_specs
    from app.streaming.worker import configure_logging

    configure_logging()
    load_env()
    settings = kafka_settings()
    if settings is None:
        logger.error("Set KAFKA_BOOTSTRAP_SERVERS to run the S3 archiver.")
        return 2
    archive = archive_settings()
    if archive is None:
        logger.error("Set ARCHIVE_S3_BUCKET to the bucket the archiver writes to.")
        return 2

    import boto3
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        # Fail now, with one clear line, rather than after the first buffer fills. Creating the client can fail
        # too, e.g. with an access key but no secret, or an AWS_PROFILE that does not exist.
        s3 = boto3.client("s3")
        s3.head_bucket(Bucket=archive.bucket)
    except (BotoCoreError, ClientError) as exc:
        logger.error("Cannot reach s3://%s (check AWS credentials, region and bucket name): %s", archive.bucket, exc)
        return 2

    ensure_topics(AdminClient({"bootstrap.servers": settings.bootstrap_servers}), topic_specs(settings))
    consumer = Consumer(consumer_config(settings, ARCHIVER_GROUP, role="s3-archiver"))
    dlq = DeadLetterQueue(Producer(producer_config(settings, role="s3-archiver-dlq")), settings.dead_letter_topic)
    stop = threading.Event()
    stop_on_signals(stop)

    logger.info(
        "Archiving %s to s3://%s/%s/bars/ every %.0fs or %d bars per partition",
        settings.bars_topic,
        archive.bucket,
        archive.prefix,
        archive.flush_seconds,
        archive.max_records,
    )
    stats = S3Archiver(consumer, settings.bars_topic, s3, archive, dlq).run(stop)
    logger.info("Stopped: %d bars in %d files, %d dead-lettered", stats.bars, stats.files, stats.dead_lettered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
