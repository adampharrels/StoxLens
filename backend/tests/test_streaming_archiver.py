import io
import threading
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pyarrow.parquet as pq
import pytest
from confluent_kafka import TopicPartition

from app.streaming.archiver import (
    BAR_SCHEMA,
    ArchiveSettings,
    S3Archiver,
    archive_settings,
    object_key,
    to_parquet,
)
from app.streaming.consumer import DeadLetterQueue
from app.streaming.events import BarEvent, encode_bar

TOPIC = "market.bars.1m"
START = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)
SETTINGS = ArchiveSettings(bucket="stoxlens-test", prefix="stoxlens", flush_seconds=60, max_records=1_000)


def _bar(minute: int, *, ticker: str = "MSFT", start: datetime = START) -> BarEvent:
    stamp = (start + timedelta(minutes=minute)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return BarEvent(ticker, stamp, 100.0 + minute, 101.0 + minute, 99.0 + minute, 100.5 + minute, 1_000, 10, 100.2, "alpaca_iex")


class _Message:
    def __init__(self, value: bytes | None, *, partition: int, offset: int) -> None:
        self._value, self._partition, self._offset = value, partition, offset

    def error(self) -> Any:
        return None

    def value(self) -> bytes | None:
        return self._value

    def key(self) -> bytes | None:
        return b"MSFT"

    def headers(self) -> list[tuple[str, bytes]]:
        return []

    def topic(self) -> str:
        return TOPIC

    def partition(self) -> int:
        return self._partition

    def offset(self) -> int:
        return self._offset


def _msg(bar: BarEvent, *, partition: int = 0, offset: int) -> _Message:
    return _Message(encode_bar(bar)[1], partition=partition, offset=offset)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _Consumer:
    """Each step is a list of messages, a ("tick", seconds) clock move, or a ("revoke", partitions) rebalance.
    When the steps run out, the loop is asked to stop."""

    def __init__(self, steps: list[Any], stop: threading.Event, clock: _Clock) -> None:
        self.steps, self.stop, self.clock = steps, stop, clock
        self.commits: list[tuple[int, int]] = []
        self.callbacks: dict[str, Any] = {}
        self.closed = False

    def subscribe(self, topics: list[str], **callbacks: Any) -> None:
        self.callbacks = callbacks

    def consume(self, num_messages: int = 1, timeout: float = 1) -> list[_Message]:
        if not self.steps:
            self.stop.set()
            return []
        step = self.steps.pop(0)
        if isinstance(step, tuple) and step[0] == "tick":
            self.clock.now += step[1]
            return []
        if isinstance(step, tuple) and step[0] == "revoke":
            self.callbacks["on_revoke"](self, [TopicPartition(TOPIC, p) for p in step[1]])
            return []
        return step

    def commit(self, offsets: list[TopicPartition] | None = None, asynchronous: bool = True) -> None:
        assert offsets is not None, "the archiver must commit explicit offsets"
        self.commits += [(item.partition, item.offset) for item in offsets]

    def close(self) -> None:
        self.closed = True


class _Store:
    def __init__(self, fail: bool = False) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail = fail

    def put_object(self, *, Bucket: str, Key: str, Body: bytes) -> None:  # noqa: N803 (boto3's argument names)
        assert Bucket == SETTINGS.bucket
        if self.fail:
            raise ConnectionError("S3 unavailable")
        self.objects[Key] = Body


class _Producer:
    def __init__(self, delivery_error: Any = None) -> None:
        self.produced: list[dict[str, Any]] = []
        self.delivery_error = delivery_error
        self._callbacks: list[Any] = []

    def produce(self, topic: str, **kwargs: Any) -> None:
        self.produced.append({"topic": topic, **kwargs})
        self._callbacks.append(kwargs.get("on_delivery"))

    def poll(self, timeout: float = 0) -> int:
        return 0

    def flush(self, timeout: float = 0) -> int:
        for callback in self._callbacks:
            if callback is not None:
                callback(self.delivery_error, None)
        self._callbacks.clear()
        return 0


def _run(
    steps: list[Any], *, store: _Store | None = None, producer: _Producer | None = None, settings: ArchiveSettings = SETTINGS
) -> tuple[S3Archiver, _Consumer, _Store, _Producer]:
    stop, clock = threading.Event(), _Clock()
    consumer = _Consumer(steps, stop, clock)
    store = store or _Store()
    producer = producer or _Producer()
    archiver = S3Archiver(consumer, TOPIC, store, settings, DeadLetterQueue(producer, "market.bars.dlq"), clock=clock)
    archiver.run(stop)
    return archiver, consumer, store, producer


def _rows(body: bytes) -> list[dict[str, Any]]:
    return pq.read_table(io.BytesIO(body)).to_pylist()


def test_bars_wait_in_the_buffer_until_it_is_old_enough_then_land_as_one_file_and_commit() -> None:
    steps: list[Any] = [
        [_msg(_bar(0), offset=0), _msg(_bar(1), offset=1)],
        ("tick", 30),
        [_msg(_bar(2), offset=2)],
    ]
    # Halfway to the flush age nothing is written; the clean stop at the end archives what is left.
    archiver, consumer, store, _ = _run(steps)
    assert list(store.objects) == ["stoxlens/bars/date=2026-12-11/p000-00000000000000000000-00000000000000000002.parquet"]
    assert [row["kafka_offset"] for row in _rows(store.objects[next(iter(store.objects))])] == [0, 1, 2]
    assert consumer.commits == [(0, 3)]  # the next offset to read, so a restart starts after the archived bars
    assert consumer.closed
    assert archiver.stats.files == 1 and archiver.stats.bars == 3


def test_each_partition_flushes_on_its_own_schedule_and_commits_only_itself() -> None:
    steps: list[Any] = [
        [_msg(_bar(0), partition=0, offset=10)],
        ("tick", 40),
        [_msg(_bar(0, ticker="AAPL"), partition=1, offset=7)],
        ("tick", 25),  # partition 0's buffer is now 65s old, so it is archived; partition 1's is only 25s old
        [_msg(_bar(1), partition=0, offset=11)],  # starts a new buffer for partition 0
    ]
    _, consumer, store, _ = _run(steps)
    # Partition 0 was archived and committed on its own first; the clean stop then archives what is left.
    assert consumer.commits == [(0, 11), (1, 8), (0, 12)]
    assert sorted(store.objects) == [
        "stoxlens/bars/date=2026-12-11/p000-00000000000000000010-00000000000000000010.parquet",
        "stoxlens/bars/date=2026-12-11/p000-00000000000000000011-00000000000000000011.parquet",
        "stoxlens/bars/date=2026-12-11/p001-00000000000000000007-00000000000000000007.parquet",
    ]


def test_a_full_buffer_flushes_without_waiting_for_its_age() -> None:
    settings = ArchiveSettings(bucket=SETTINGS.bucket, prefix="stoxlens", flush_seconds=3_600, max_records=2)
    steps: list[Any] = [[_msg(_bar(0), offset=0), _msg(_bar(1), offset=1), _msg(_bar(2), offset=2)]]
    _, consumer, store, _ = _run(steps, settings=settings)
    assert consumer.commits[0] == (0, 3)  # three bars read in one batch, flushed together once the limit was hit
    assert len(store.objects) == 1


def test_bars_from_two_utc_days_go_to_two_files_named_by_each_days_offsets() -> None:
    late = datetime(2026, 12, 11, 23, 58, tzinfo=UTC)
    steps: list[Any] = [[_msg(_bar(m, start=late), offset=100 + m) for m in range(4)]]  # 23:58, 23:59, 00:00, 00:01
    _, consumer, store, _ = _run(steps)
    assert sorted(store.objects) == [
        "stoxlens/bars/date=2026-12-11/p000-00000000000000000100-00000000000000000101.parquet",
        "stoxlens/bars/date=2026-12-12/p000-00000000000000000102-00000000000000000103.parquet",
    ]
    assert consumer.commits == [(0, 104)]


def _deduplicated_offsets(store: _Store) -> list[int]:
    """What a query sees after dropping repeats by (kafka_partition, kafka_offset)."""
    return sorted({(row["kafka_partition"], row["kafka_offset"]) for body in store.objects.values() for row in _rows(body)})


def test_reprocessing_after_a_crash_adds_an_overlapping_file_that_queries_deduplicate() -> None:
    first_try = [[_msg(_bar(m), offset=m) for m in range(3)]]
    _, _, store, _ = _run(first_try, store=_Store())
    # Suppose that run crashed after the upload but before the commit: the group re-reads from offset 0, and by
    # now more bars have arrived.
    retry = [[_msg(_bar(m), offset=m) for m in range(5)]]
    _, _, store, _ = _run(retry, store=store)
    assert sorted(store.objects) == [
        "stoxlens/bars/date=2026-12-11/p000-00000000000000000000-00000000000000000002.parquet",
        "stoxlens/bars/date=2026-12-11/p000-00000000000000000000-00000000000000000004.parquet",
    ]
    assert _deduplicated_offsets(store) == [(0, m) for m in range(5)]


def test_a_late_upload_from_a_former_owner_cannot_replace_the_new_owners_committed_file() -> None:
    store = _Store()
    # The new owner re-read offsets 0-4, archived them and committed offset 5...
    _, new_owner, store, _ = _run([[_msg(_bar(m), offset=m) for m in range(5)]], store=store)
    assert new_owner.commits == [(0, 5)]
    newest = dict(store.objects)
    # ...then the old owner's slow upload of offsets 0-2 finally lands. Its name differs, so nothing is replaced.
    _run([[_msg(_bar(m), offset=m) for m in range(3)]], store=store)
    assert all(store.objects[key] == body for key, body in newest.items())
    assert _deduplicated_offsets(store) == [(0, m) for m in range(5)]


def test_a_failed_upload_commits_nothing_so_the_bars_are_read_again() -> None:
    steps: list[Any] = [[_msg(_bar(0), offset=0)], ("tick", 61), []]
    stop, clock = threading.Event(), _Clock()
    consumer = _Consumer(steps, stop, clock)
    archiver = S3Archiver(consumer, TOPIC, _Store(fail=True), SETTINGS, DeadLetterQueue(_Producer(), "dlq"), clock=clock)
    with pytest.raises(ConnectionError):
        archiver.run(stop)
    assert consumer.commits == []
    assert consumer.closed


def test_unreadable_messages_are_dead_lettered_and_their_offsets_still_committed() -> None:
    steps: list[Any] = [[_msg(_bar(0), offset=0), _Message(b"not json", partition=0, offset=1), _msg(_bar(2), offset=2)]]
    archiver, consumer, store, producer = _run(steps)
    assert [p["topic"] for p in producer.produced] == ["market.bars.dlq"]
    assert [row["kafka_offset"] for row in _rows(next(iter(store.objects.values())))] == [0, 2]
    assert consumer.commits == [(0, 3)]
    assert archiver.stats.dead_lettered == 1


def test_a_volume_too_big_for_parquet_is_dead_lettered_instead_of_failing_the_upload_forever() -> None:
    import json

    huge = json.dumps({**json.loads(encode_bar(_bar(1))[1]), "volume": 2**63}).encode()
    steps: list[Any] = [[_msg(_bar(0), offset=0), _Message(huge, partition=0, offset=1), _msg(_bar(2), offset=2)]]
    archiver, consumer, store, producer = _run(steps)
    assert [p["value"] for p in producer.produced] == [huge]
    assert [row["kafka_offset"] for row in _rows(next(iter(store.objects.values())))] == [0, 2]
    assert consumer.commits == [(0, 3)]


def test_an_unconfirmed_dead_letter_write_blocks_the_commit() -> None:
    steps: list[Any] = [[_Message(b"not json", partition=0, offset=0)]]
    stop, clock = threading.Event(), _Clock()
    consumer = _Consumer(steps, stop, clock)
    dlq = DeadLetterQueue(_Producer(delivery_error="timed out"), "market.bars.dlq")
    with pytest.raises(RuntimeError, match="not committing"):
        S3Archiver(consumer, TOPIC, _Store(), SETTINGS, dlq, clock=clock).run(stop)
    assert consumer.commits == []


def test_a_partition_that_moves_away_drops_its_buffer_without_writing_or_committing() -> None:
    steps: list[Any] = [
        [_msg(_bar(0), partition=0, offset=0), _msg(_bar(0, ticker="AAPL"), partition=1, offset=0)],
        ("revoke", [1]),
    ]
    _, consumer, store, _ = _run(steps)
    assert consumer.commits == [(0, 1)]  # only the partition still owned is archived at the clean stop
    assert list(store.objects) == ["stoxlens/bars/date=2026-12-11/p000-00000000000000000000-00000000000000000000.parquet"]


def test_parquet_files_carry_typed_columns_and_kafka_positions() -> None:
    body = to_parquet(4, [(42, _bar(5))])
    table = pq.read_table(io.BytesIO(body))
    assert table.schema.equals(BAR_SCHEMA)
    row = table.to_pylist()[0]
    assert row["ticker"] == "MSFT"
    assert row["minute"] == datetime(2026, 12, 11, 15, 5, tzinfo=UTC)
    assert row["close"] == 105.5
    assert (row["kafka_partition"], row["kafka_offset"]) == (4, 42)
    assert row["event_id"] == "MSFT:2026-12-11T15:05:00Z"


def test_object_keys_sort_in_offset_order() -> None:
    keys = [object_key("p", date(2026, 12, 11), 3, offset, offset + 5) for offset in (9, 10, 100)]
    assert keys == sorted(keys)


def test_archive_settings_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ARCHIVE_S3_BUCKET", raising=False)
    assert archive_settings() is None
    monkeypatch.setenv("ARCHIVE_S3_BUCKET", "my-bucket")
    monkeypatch.setenv("ARCHIVE_S3_PREFIX", "/market-data/")
    monkeypatch.setenv("ARCHIVE_FLUSH_SECONDS", "30")
    monkeypatch.setenv("ARCHIVE_MAX_RECORDS", "not a number")
    assert archive_settings() == ArchiveSettings(bucket="my-bucket", prefix="market-data", flush_seconds=30, max_records=10_000)


def test_main_stops_with_one_clear_line_when_the_bucket_is_not_set(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    from app.streaming import archiver

    monkeypatch.setattr("app.env.load_env", lambda: None)
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "localhost:9092")
    monkeypatch.delenv("ARCHIVE_S3_BUCKET", raising=False)

    assert archiver.main() == 2
    assert "Set ARCHIVE_S3_BUCKET" in caplog.text


def test_main_checks_the_bucket_before_touching_kafka(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    import boto3
    from botocore.exceptions import ClientError

    from app.streaming import archiver

    class _S3:
        def head_bucket(self, *, Bucket: str) -> None:  # noqa: N803
            raise ClientError({"Error": {"Code": "403", "Message": "Forbidden"}}, "HeadBucket")

    monkeypatch.setattr("app.env.load_env", lambda: None)
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "localhost:1")  # never contacted
    monkeypatch.setenv("ARCHIVE_S3_BUCKET", "not-mine")
    monkeypatch.setattr(boto3, "client", lambda service: _S3())

    assert archiver.main() == 2
    assert "Cannot reach s3://not-mine" in caplog.text


@pytest.mark.parametrize("problem", ["partial-credentials", "unknown-profile"])
def test_main_stops_with_one_clear_line_when_the_s3_client_cannot_be_created(
    problem: str, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    import boto3
    from botocore.exceptions import PartialCredentialsError, ProfileNotFound

    from app.streaming import archiver

    errors = {
        "partial-credentials": PartialCredentialsError(provider="env", cred_var="AWS_SECRET_ACCESS_KEY"),
        "unknown-profile": ProfileNotFound(profile="missing"),
    }
    error = errors[problem]

    def client(service: str) -> None:
        raise error

    monkeypatch.setattr("app.env.load_env", lambda: None)
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "localhost:1")  # never contacted
    monkeypatch.setenv("ARCHIVE_S3_BUCKET", "my-bucket")
    monkeypatch.setattr(boto3, "client", client)

    assert archiver.main() == 2
    assert "Cannot reach s3://my-bucket" in caplog.text
