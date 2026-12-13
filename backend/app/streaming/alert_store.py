"""Consumer group "alert-store": save intraday alerts to Postgres for the Today page.

Run with: python -m app.streaming.alert_store

The alert processor never writes to the database itself. Writing to Kafka and Postgres in one step is a
"dual write": if the process died between the two, they would disagree. Instead the processor writes only
to Kafka, and this consumer turns the topic into a table, idempotently by alert id.
"""

from collections.abc import Callable

from app.streaming.config import ALERT_STORE_GROUP, KafkaSettings
from app.streaming.events import AlertEvent, decode_alert
from app.streaming.stores import insert_alerts
from app.streaming.worker import run_consumer_process


def build_handler(settings: KafkaSettings) -> Callable[[list[AlertEvent]], None]:
    from app.db import session as db_session

    def handle(alerts: list[AlertEvent]) -> None:
        assert db_session.SessionLocal is not None
        with db_session.SessionLocal() as db:
            insert_alerts(db, alerts)

    return handle


def main() -> int:
    return run_consumer_process(
        role="alert-store",
        group_id=ALERT_STORE_GROUP,
        topic=lambda settings: settings.alerts_topic,
        decode=decode_alert,
        build_handler=build_handler,
    )


if __name__ == "__main__":
    raise SystemExit(main())
