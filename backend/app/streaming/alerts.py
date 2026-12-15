"""Consumer group "intraday-alerts": a stateful stream processor that turns minute bars into alerts.

Run with: python -m app.streaming.alerts

For each ticker it keeps the last `window` bars in memory and flags:
- volume_spike: a minute's volume is at least `volume_multiple` times the recent average.
- abnormal_move: a one-minute return is at least `move_sigmas` standard deviations of recent one-minute
  returns. Only bars one minute apart count: the first bar after a gap (overnight, or a minute with no
  trades) is not a one-minute move.

State lives in memory, split the way Kafka splits the work: one detector per partition, each keyed by
ticker. When the group gives this process a partition (at startup, or when another member leaves),
`warm_up` re-reads the bars just before the group's committed offset to rebuild that partition's state.
When a partition is taken away, its state is dropped, because it stops updating once another member owns
the partition. So a restart or a move neither forgets each ticker's history nor loses the alerts of a
batch that failed before its commit, and several processes can share the work.

Alerts are published to their own topic. Offsets are committed only after the alerts are confirmed, so a
crash re-processes the batch and may re-send alerts; alert ids are deterministic, so the alert store keeps
one copy.
"""

import logging
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import pairwise
from statistics import fmean, pstdev
from typing import Any, Protocol

from confluent_kafka import TopicPartition

from app.streaming.config import ALERT_PROCESSOR_GROUP, KafkaSettings
from app.streaming.consumer import Record
from app.streaming.events import DECODE_ERRORS, AlertEvent, BarEvent, decode_bar, parse_minute
from app.streaming.producer import AlertPublisher
from app.streaming.worker import run_consumer_process

logger = logging.getLogger(__name__)

ONE_MINUTE = timedelta(minutes=1)
# Per partition: enough for the last 30 bars of ~65 tickers sharing a partition, and quick to read.
WARM_UP_MESSAGES = 2_000


@dataclass
class _TickerState:
    bars: deque[BarEvent]
    last_minute: datetime | None = None


@dataclass
class IntradayAlertDetector:
    window: int = 30
    min_history: int = 20
    volume_multiple: float = 3.0
    move_sigmas: float = 3.0
    _state: dict[str, _TickerState] = field(default_factory=dict, repr=False)

    def observe(self, bar: BarEvent) -> list[AlertEvent]:
        state = self._state.setdefault(bar.ticker, _TickerState(deque(maxlen=self.window + 1)))
        minute = parse_minute(bar.timestamp)
        if state.last_minute is not None and minute <= state.last_minute:
            # A redelivered or late bar: counting it again would skew the averages.
            return []

        history = list(state.bars)
        alerts: list[AlertEvent] = []
        if len(history) >= self.min_history:
            alerts += self._volume_spike(bar, history[-self.window :])
            alerts += self._abnormal_move(bar, history)
        state.bars.append(bar)
        state.last_minute = minute
        return alerts

    def _volume_spike(self, bar: BarEvent, recent: list[BarEvent]) -> list[AlertEvent]:
        average = fmean(item.volume for item in recent)
        if average <= 0 or bar.volume < self.volume_multiple * average:
            return []
        ratio = bar.volume / average
        return [
            _alert(
                bar,
                "volume_spike",
                "Intraday volume spike",
                f"Volume of {bar.volume:,} is {ratio:.1f}x the average of the previous {len(recent)} minutes.",
            )
        ]

    def _abnormal_move(self, bar: BarEvent, history: list[BarEvent]) -> list[AlertEvent]:
        if not history[-1].close or not _one_minute_apart(history[-1], bar):
            return []
        returns = [
            current.close / previous.close - 1
            for previous, current in pairwise(history)
            if previous.close and _one_minute_apart(previous, current)
        ]
        if len(returns) < self.min_history - 1:
            return []
        typical = pstdev(returns)
        move = bar.close / history[-1].close - 1
        if typical <= 0 or abs(move) < self.move_sigmas * typical:
            return []
        return [
            _alert(
                bar,
                "abnormal_move",
                "Abnormal one-minute move",
                f"Price moved {move:+.2%} in one minute, {abs(move) / typical:.1f}x the typical move "
                f"of the previous {len(returns)} minutes.",
            )
        ]


def _one_minute_apart(earlier: BarEvent, later: BarEvent) -> bool:
    return parse_minute(later.timestamp) - parse_minute(earlier.timestamp) == ONE_MINUTE


def _alert(bar: BarEvent, code: str, label: str, detail: str) -> AlertEvent:
    return AlertEvent(ticker=bar.ticker, timestamp=bar.timestamp, code=code, label=label, detail=detail, impact=2)


def process_bars(detector: IntradayAlertDetector, publisher: AlertPublisher, bars: Iterable[BarEvent]) -> int:
    """Publish alerts for a batch and wait for Kafka to confirm them; return how many were sent."""
    return publish_confirmed(publisher, [alert for bar in bars for alert in detector.observe(bar)])


def publish_confirmed(publisher: AlertPublisher, alerts: list[AlertEvent]) -> int:
    """Publish alerts and wait for Kafka to confirm every one; return how many were sent."""
    failed_before = publisher.failed
    for alert in alerts:
        publisher.publish(alert)
    # Still queued, or rejected by Kafka (a failed message leaves the queue too, so check both). Raising
    # skips the offset commit, so the batch is processed again rather than losing alerts.
    if publisher.flush(30) > 0 or publisher.failed > failed_before:
        raise RuntimeError("Alerts were not confirmed by Kafka; the batch will be reprocessed.")
    return len(alerts)


class AlertProcessor:
    """The consumer loop's handler: one detector per owned partition, following partitions as they move.

    `rebuild` fills fresh detectors (keyed by partition) from Kafka and returns how many bars it replayed.
    """

    def __init__(
        self, publisher: AlertPublisher, rebuild: Callable[[Mapping[int, IntradayAlertDetector]], int]
    ) -> None:
        self._publisher = publisher
        self._rebuild = rebuild
        self._detectors: dict[int, IntradayAlertDetector] = {}

    @property
    def partitions(self) -> list[int]:
        return sorted(self._detectors)

    def on_assign(self, partitions: list[int]) -> None:
        if not partitions:
            return
        fresh = {partition: IntradayAlertDetector() for partition in partitions}
        replayed = self._rebuild(fresh)
        self._detectors.update(fresh)
        logger.info("Assigned partitions %s: rebuilt their state from %d earlier bars", sorted(partitions), replayed)

    def on_revoke(self, partitions: list[int]) -> None:
        dropped = [partition for partition in partitions if self._detectors.pop(partition, None) is not None]
        if dropped:
            logger.info("Revoked partitions %s: dropped their state", sorted(dropped))

    def process(self, records: list[Record[BarEvent]]) -> None:
        alerts: list[AlertEvent] = []
        for record in records:
            # on_assign always runs first, so the detector exists; setdefault only guards against surprises.
            detector = self._detectors.setdefault(record.partition, IntradayAlertDetector())
            alerts += detector.observe(record.value)
        publish_confirmed(self._publisher, alerts)


class WarmUpConsumer(Protocol):
    def committed(self, *args: Any, **kwargs: Any) -> list[TopicPartition]: ...

    def get_watermark_offsets(self, *args: Any, **kwargs: Any) -> tuple[int, int]: ...

    def assign(self, *args: Any, **kwargs: Any) -> None: ...

    def consume(self, *args: Any, **kwargs: Any) -> list[Any]: ...


def warm_up(
    detectors: Mapping[int, IntradayAlertDetector],
    consumer: WarmUpConsumer,
    topic: str,
    *,
    messages_per_partition: int = WARM_UP_MESSAGES,
    timeout: float = 10,
    max_idle_polls: int = 5,
) -> int:
    """Rebuild each partition's detector from the bars just before the group's committed offset.

    `detectors` maps each partition to rebuild to its (fresh) detector. Kafka still holds bars that were
    already processed, so reading them again restores each ticker's recent history. Their alerts are
    discarded: those bars were fully handled before the commit. Partitions the group has never committed
    are skipped, because the group reads them from the start anyway. `consumer` must use the group's id (to
    look up its offsets) and is only assigned partitions, never subscribed, so it does not join the group or
    commit anything. Returns the number of bars replayed.
    """
    partitions = [TopicPartition(topic, partition) for partition in sorted(detectors)]
    if not partitions:
        return 0
    ends: dict[int, int] = {}
    starts: list[TopicPartition] = []
    for item in consumer.committed(partitions, timeout=timeout):
        if item.offset < 0:
            continue
        low, _ = consumer.get_watermark_offsets(TopicPartition(topic, item.partition), timeout=timeout)
        start = max(low, item.offset - messages_per_partition)
        if start < item.offset:
            ends[item.partition] = item.offset
            starts.append(TopicPartition(topic, item.partition, start))
    if not starts:
        return 0

    consumer.assign(starts)
    replayed = 0
    idle_polls = 0
    while ends and idle_polls < max_idle_polls:
        messages = consumer.consume(num_messages=500, timeout=1.0)
        idle_polls = 0 if messages else idle_polls + 1
        for message in messages:
            if message.error() is not None:
                continue
            end = ends.get(message.partition())
            if end is None or message.offset() >= end:
                continue
            if message.offset() >= end - 1:
                del ends[message.partition()]
            try:
                bar = decode_bar(message.value())
            except DECODE_ERRORS:
                continue  # already dead-lettered when it was first read
            detectors[message.partition()].observe(bar)
            replayed += 1
    return replayed


def build_handler(settings: KafkaSettings, group_id: str = ALERT_PROCESSOR_GROUP) -> AlertProcessor:
    from confluent_kafka import Consumer, Producer

    from app.streaming.consumer import consumer_config
    from app.streaming.producer import producer_config

    def rebuild(detectors: Mapping[int, IntradayAlertDetector]) -> int:
        reader = Consumer(consumer_config(settings, group_id, role="intraday-alerts-warmup"))
        try:
            return warm_up(detectors, reader, settings.bars_topic)
        finally:
            reader.close()

    publisher = AlertPublisher(Producer(producer_config(settings, role="intraday-alerts")), settings.alerts_topic)
    return AlertProcessor(publisher, rebuild)


def main() -> int:
    return run_consumer_process(
        role="intraday-alerts",
        group_id=ALERT_PROCESSOR_GROUP,
        topic=lambda settings: settings.bars_topic,
        decode=decode_bar,
        build_handler=build_handler,
        needs_database=False,
    )


if __name__ == "__main__":
    raise SystemExit(main())
