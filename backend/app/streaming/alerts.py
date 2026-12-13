"""Consumer group "intraday-alerts": a stateful stream processor that turns minute bars into alerts.

Run with: python -m app.streaming.alerts

For each ticker it keeps the last `window` bars in memory and flags:
- volume_spike: a minute's volume is at least `volume_multiple` times the recent average.
- abnormal_move: a one-minute return is at least `move_sigmas` standard deviations of recent one-minute
  returns.

State lives in memory, partitioned by ticker the same way the topic is, so each processor instance only
holds state for the partitions it owns. After a restart the state is empty and each ticker needs
`min_history` bars before it can alert again; replaying the topic (app.streaming.replay) rebuilds it.

Alerts are published to their own topic. Offsets are committed only after the alerts are confirmed, so a
crash re-processes the batch and may re-send alerts; alert ids are deterministic, so the alert store keeps
one copy.
"""

from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from itertools import pairwise
from statistics import fmean, pstdev

from app.streaming.config import ALERT_PROCESSOR_GROUP, KafkaSettings
from app.streaming.events import AlertEvent, BarEvent, decode_bar, parse_minute
from app.streaming.producer import AlertPublisher
from app.streaming.worker import run_consumer_process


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
        returns = [current.close / previous.close - 1 for previous, current in pairwise(history) if previous.close]
        if len(returns) < self.min_history - 1 or not history[-1].close:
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


def _alert(bar: BarEvent, code: str, label: str, detail: str) -> AlertEvent:
    return AlertEvent(ticker=bar.ticker, timestamp=bar.timestamp, code=code, label=label, detail=detail, impact=2)


def process_bars(detector: IntradayAlertDetector, publisher: AlertPublisher, bars: Iterable[BarEvent]) -> int:
    """Publish alerts for a batch and wait for Kafka to confirm them; return how many were sent."""
    sent = 0
    for bar in bars:
        for alert in detector.observe(bar):
            publisher.publish(alert)
            sent += 1
    if publisher.flush(30) > 0:
        # Raising skips the offset commit, so the batch is processed again rather than losing alerts.
        raise RuntimeError("Alerts were not confirmed by Kafka; the batch will be reprocessed.")
    return sent


def build_handler(settings: KafkaSettings) -> Callable[[list[BarEvent]], None]:
    from confluent_kafka import Producer

    from app.streaming.producer import producer_config

    detector = IntradayAlertDetector()
    publisher = AlertPublisher(Producer(producer_config(settings, role="intraday-alerts")), settings.alerts_topic)

    def handle(bars: list[BarEvent]) -> None:
        process_bars(detector, publisher, bars)

    return handle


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
