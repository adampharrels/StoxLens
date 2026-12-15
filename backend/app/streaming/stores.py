"""Idempotent database writes for the Kafka sinks, plus the reads the API and live chart use.

Kafka delivers at least once, so the same message can arrive twice. Writes are keyed on each event's
natural key and use INSERT ... ON CONFLICT, so a second delivery changes nothing:
- bars upsert on (ticker, minute): a repeat rewrites identical values; a corrected bar replaces the old one.
- alerts insert-or-ignore on alert_id: an alert is a fact about a past minute and never changes.
"""

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from app.db import models
from app.streaming.events import AlertEvent, BarEvent, format_minute, parse_minute
from app.timeutil import utcnow_naive

_BAR_VALUE_COLUMNS = ("open", "high", "low", "close", "volume", "trade_count", "vwap", "source", "updated_at")


def _insert(db: Session, table: Any) -> Any:
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        return postgresql.insert(table)
    if dialect == "sqlite":
        return sqlite.insert(table)
    raise RuntimeError(f"Idempotent writes are not implemented for {dialect}.")


def upsert_bars(db: Session, bars: Sequence[BarEvent]) -> int:
    """Write bars and return how many distinct (ticker, minute) rows the batch touched."""
    now = utcnow_naive()
    rows: dict[tuple[str, datetime], dict[str, Any]] = {}
    for bar in bars:
        minute = parse_minute(bar.timestamp)
        # One row per key per statement: Postgres refuses to update the same row twice in one INSERT.
        # Later messages in a partition are newer, so the last one wins.
        rows[(bar.ticker, minute)] = {
            "ticker": bar.ticker,
            "minute": minute,
            "open": bar.open,
            "high": bar.high,
            "low": bar.low,
            "close": bar.close,
            "volume": bar.volume,
            "trade_count": bar.trade_count,
            "vwap": bar.vwap,
            "source": bar.source,
            "updated_at": now,
        }
    if not rows:
        return 0
    statement = _insert(db, models.MinuteBar.__table__).values(list(rows.values()))
    statement = statement.on_conflict_do_update(
        index_elements=["ticker", "minute"],
        set_={column: statement.excluded[column] for column in _BAR_VALUE_COLUMNS},
    )
    db.execute(statement)
    db.commit()
    return len(rows)


def insert_alerts(db: Session, alerts: Sequence[AlertEvent]) -> int:
    rows = {
        alert.alert_id: {
            "alert_id": alert.alert_id,
            "ticker": alert.ticker,
            "minute": parse_minute(alert.timestamp),
            "code": alert.code,
            "label": alert.label,
            "detail": alert.detail,
            "impact": alert.impact,
            "created_at": utcnow_naive(),
        }
        for alert in alerts
    }
    if not rows:
        return 0
    statement = _insert(db, models.IntradayAlert.__table__).values(list(rows.values()))
    db.execute(statement.on_conflict_do_nothing(index_elements=["alert_id"]))
    db.commit()
    return len(rows)


def recent_bars(db: Session, ticker: str, limit: int = 60) -> list[BarEvent]:
    """The latest stored bars for a ticker, oldest first, for the live chart's initial history."""
    rows = db.scalars(
        select(models.MinuteBar)
        .where(models.MinuteBar.ticker == ticker.upper())
        .order_by(desc(models.MinuteBar.minute))
        .limit(limit)
    ).all()
    return [
        BarEvent(
            ticker=row.ticker,
            timestamp=format_minute(row.minute),
            open=row.open,
            high=row.high,
            low=row.low,
            close=row.close,
            volume=row.volume,
            trade_count=row.trade_count,
            vwap=row.vwap,
            source=row.source,
        )
        for row in reversed(rows)
    ]


def recent_alerts(db: Session, *, since_hours: int = 24, limit: int = 50) -> list[models.IntradayAlert]:
    since = utcnow_naive() - timedelta(hours=since_hours)
    return list(
        db.scalars(
            select(models.IntradayAlert)
            .where(models.IntradayAlert.minute >= since)
            .order_by(desc(models.IntradayAlert.minute), models.IntradayAlert.ticker)
            .limit(limit)
        ).all()
    )
