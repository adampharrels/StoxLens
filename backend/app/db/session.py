import os
import time
from collections.abc import Generator
from typing import Any

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import Base

DATABASE_URL = os.getenv("DATABASE_URL")

engine = create_engine(DATABASE_URL) if DATABASE_URL else None
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine) if engine else None


def init_db(attempts: int = 3) -> None:
    global SessionLocal, engine
    current = engine
    if current is None:
        return
    for attempt in range(1, attempts + 1):
        try:
            Base.metadata.create_all(bind=current)
            _ensure_company_metadata_columns()
            _ensure_watchlist_note_columns()
            _ensure_triage_snapshot_columns()
            return
        except SQLAlchemyError as exc:
            if attempt < attempts:
                # The web server and the stream workers start together. On a fresh database another process
                # can create a table between our existence check and our CREATE; the next attempt sees it.
                time.sleep(0.5 * attempt)
                continue
            print(f"Database unavailable; using in-memory report storage. Reason: {exc}")
            current.dispose()
            engine = None
            SessionLocal = None


def _ensure_watchlist_note_columns() -> None:
    if engine is None:
        return

    inspector = inspect(engine)
    if "watchlist_items" not in inspector.get_table_names():
        return

    existing = {column["name"] for column in inspector.get_columns("watchlist_items")}
    checked_at_type = "TIMESTAMP WITH TIME ZONE" if engine.dialect.name == "postgresql" else "TIMESTAMP"
    statements = {
        "watch_reason": "ALTER TABLE watchlist_items ADD COLUMN watch_reason TEXT NOT NULL DEFAULT ''",
        "main_risk": "ALTER TABLE watchlist_items ADD COLUMN main_risk TEXT NOT NULL DEFAULT ''",
        "change_my_mind": "ALTER TABLE watchlist_items ADD COLUMN change_my_mind TEXT NOT NULL DEFAULT ''",
        "last_check_status": "ALTER TABLE watchlist_items ADD COLUMN last_check_status VARCHAR(32)",
        "last_check_message": "ALTER TABLE watchlist_items ADD COLUMN last_check_message TEXT",
        "last_checked_at": f"ALTER TABLE watchlist_items ADD COLUMN last_checked_at {checked_at_type}",
    }
    with engine.begin() as connection:
        for column, statement in statements.items():
            if column not in existing:
                connection.execute(text(statement))


def _ensure_company_metadata_columns() -> None:
    if engine is None:
        return

    inspector = inspect(engine)
    if "companies" not in inspector.get_table_names():
        return

    existing = {column["name"] for column in inspector.get_columns("companies")}
    statements = {
        "currency": "ALTER TABLE companies ADD COLUMN currency VARCHAR(12) NOT NULL DEFAULT ''",
        "market_cap": "ALTER TABLE companies ADD COLUMN market_cap BIGINT",
        "pe_ratio": "ALTER TABLE companies ADD COLUMN pe_ratio FLOAT",
        "eps": "ALTER TABLE companies ADD COLUMN eps FLOAT",
        "revenue_ttm": "ALTER TABLE companies ADD COLUMN revenue_ttm BIGINT",
        "revenue_growth_yoy": "ALTER TABLE companies ADD COLUMN revenue_growth_yoy FLOAT",
        "profit_margin": "ALTER TABLE companies ADD COLUMN profit_margin FLOAT",
        "debt_to_equity": "ALTER TABLE companies ADD COLUMN debt_to_equity FLOAT",
        "dividend_yield": "ALTER TABLE companies ADD COLUMN dividend_yield FLOAT",
    }
    with engine.begin() as connection:
        for column, statement in statements.items():
            if column not in existing:
                connection.execute(text(statement))


def _ensure_triage_snapshot_columns() -> None:
    if engine is None:
        return

    # create_all does not alter existing tables, so keep local Docker databases compatible.
    inspector = inspect(engine)
    if "triage_snapshots" not in inspector.get_table_names():
        return

    existing = {column["name"] for column in inspector.get_columns("triage_snapshots")}
    json_type = "JSONB" if engine.dialect.name == "postgresql" else "JSON"
    json_default = "'[]'::jsonb" if engine.dialect.name == "postgresql" else "'[]'"
    statements = {
        "top_news": f"ALTER TABLE triage_snapshots ADD COLUMN top_news {json_type} NOT NULL DEFAULT {json_default}",
        "price_change_pct": "ALTER TABLE triage_snapshots ADD COLUMN price_change_pct FLOAT NOT NULL DEFAULT 0",
        "as_of_date": "ALTER TABLE triage_snapshots ADD COLUMN as_of_date DATE NOT NULL DEFAULT CURRENT_DATE",
        "volatility_percentile": "ALTER TABLE triage_snapshots ADD COLUMN volatility_percentile FLOAT NOT NULL DEFAULT 0",
        "volume_ratio": "ALTER TABLE triage_snapshots ADD COLUMN volume_ratio FLOAT NOT NULL DEFAULT 1",
    }
    with engine.begin() as connection:
        for column, statement in statements.items():
            if column not in existing:
                connection.execute(text(statement))


def get_db() -> Generator[Session | None, None, None]:
    if SessionLocal is None:
        yield None
        return
    db: Any = SessionLocal()
    try:
        yield db
    finally:
        db.close()
