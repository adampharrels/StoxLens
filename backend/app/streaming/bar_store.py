"""Consumer group "bar-store": save every live minute bar to Postgres.

Run with: python -m app.streaming.bar_store

At-least-once: offsets are committed only after the database transaction commits, and the upsert on
(ticker, minute) makes a redelivered batch harmless.
"""

from collections.abc import Callable

from app.streaming.config import BAR_STORE_GROUP, KafkaSettings
from app.streaming.events import BarEvent, decode_bar
from app.streaming.stores import upsert_bars
from app.streaming.worker import run_consumer_process


def build_handler(settings: KafkaSettings) -> Callable[[list[BarEvent]], None]:
    from app.db import session as db_session

    def handle(bars: list[BarEvent]) -> None:
        assert db_session.SessionLocal is not None
        with db_session.SessionLocal() as db:
            upsert_bars(db, bars)

    return handle


def main() -> int:
    return run_consumer_process(
        role="bar-store",
        group_id=BAR_STORE_GROUP,
        topic=lambda settings: settings.bars_topic,
        decode=decode_bar,
        build_handler=build_handler,
    )


if __name__ == "__main__":
    raise SystemExit(main())
