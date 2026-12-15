from datetime import date, datetime

from sqlalchemy import BigInteger, Date, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import JSON

from app.timeutil import utcnow_naive


class Base(DeclarativeBase):
    pass


JsonType = JSON().with_variant(JSONB, "postgresql")


class Company(Base):
    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ticker: Mapped[str] = mapped_column(String(24), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(160))
    exchange: Mapped[str] = mapped_column(String(40), default="")
    sector: Mapped[str] = mapped_column(String(80), default="")
    industry: Mapped[str] = mapped_column(String(120), default="")
    currency: Mapped[str] = mapped_column(String(12), default="", server_default=text("''"), nullable=False)
    market_cap: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    pe_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    eps: Mapped[float | None] = mapped_column(Float, nullable=True)
    revenue_ttm: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    revenue_growth_yoy: Mapped[float | None] = mapped_column(Float, nullable=True)
    profit_margin: Mapped[float | None] = mapped_column(Float, nullable=True)
    debt_to_equity: Mapped[float | None] = mapped_column(Float, nullable=True)
    dividend_yield: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow_naive)


class PriceHistory(Base):
    __tablename__ = "price_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ticker: Mapped[str] = mapped_column(String(24), index=True)
    date: Mapped[datetime] = mapped_column(Date, index=True)
    open: Mapped[float] = mapped_column(Float)
    high: Mapped[float] = mapped_column(Float)
    low: Mapped[float] = mapped_column(Float)
    close: Mapped[float] = mapped_column(Float)
    volume: Mapped[int] = mapped_column(Integer)
    adj_close: Mapped[float] = mapped_column(Float)


class SignalSnapshot(Base):
    __tablename__ = "signal_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ticker: Mapped[str] = mapped_column(String(24), index=True)
    as_of_date: Mapped[datetime] = mapped_column(Date)
    return_1m: Mapped[float] = mapped_column(Float)
    return_3m: Mapped[float] = mapped_column(Float)
    return_6m: Mapped[float] = mapped_column(Float)
    return_12m: Mapped[float] = mapped_column(Float)
    volatility_30d: Mapped[float] = mapped_column(Float)
    volatility_90d: Mapped[float] = mapped_column(Float)
    max_drawdown: Mapped[float] = mapped_column(Float)
    ma_signal: Mapped[str] = mapped_column(String(24))
    rsi: Mapped[float] = mapped_column(Float)
    volume_trend: Mapped[float] = mapped_column(Float)
    momentum_score: Mapped[int] = mapped_column(Integer)
    trend_score: Mapped[int] = mapped_column(Integer)
    risk_score: Mapped[int] = mapped_column(Integer)
    data_quality_score: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow_naive)
    reports: Mapped[list["ResearchReport"]] = relationship(back_populates="signal_snapshot")


class ResearchReport(Base):
    __tablename__ = "research_reports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ticker: Mapped[str] = mapped_column(String(24), index=True)
    signal_snapshot_id: Mapped[int] = mapped_column(ForeignKey("signal_snapshots.id"))
    summary: Mapped[str] = mapped_column(Text)
    positive_signals: Mapped[list[str]] = mapped_column(JsonType)
    negative_signals: Mapped[list[str]] = mapped_column(JsonType)
    risks: Mapped[list[str]] = mapped_column(JsonType)
    data_quality_notes: Mapped[list[str]] = mapped_column(JsonType)
    questions_for_research: Mapped[list[str]] = mapped_column(JsonType)
    overall_view: Mapped[str] = mapped_column(String(24))
    model_used: Mapped[str] = mapped_column(String(80))
    prompt_version: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow_naive)
    signal_snapshot: Mapped[SignalSnapshot] = relationship(back_populates="reports")


class WatchlistItem(Base):
    __tablename__ = "watchlist_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ticker: Mapped[str] = mapped_column(String(24), unique=True, index=True)
    watch_reason: Mapped[str] = mapped_column(Text, default="", server_default=text("''"), nullable=False)
    main_risk: Mapped[str] = mapped_column(Text, default="", server_default=text("''"), nullable=False)
    change_my_mind: Mapped[str] = mapped_column(Text, default="", server_default=text("''"), nullable=False)
    last_check_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_check_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow_naive)


class TriageSnapshot(Base):
    __tablename__ = "triage_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ticker: Mapped[str] = mapped_column(String(24), index=True)
    attention_score: Mapped[int] = mapped_column(Integer)
    severity: Mapped[str] = mapped_column(String(12))
    top_reasons: Mapped[list[dict[str, str | int]]] = mapped_column(JsonType)
    top_news: Mapped[list[dict[str, str | int]]] = mapped_column(JsonType, default=list, server_default=text("'[]'"), nullable=False)
    price: Mapped[float] = mapped_column(Float)
    price_change_pct: Mapped[float] = mapped_column(Float, default=0.0, server_default=text("0"), nullable=False)
    as_of_date: Mapped[date] = mapped_column(Date, default=date.today, server_default=text("CURRENT_DATE"), nullable=False)
    volume: Mapped[float] = mapped_column(Float)
    volatility_percentile: Mapped[float] = mapped_column(Float, default=0.0, server_default=text("0"), nullable=False)
    volume_ratio: Mapped[float] = mapped_column(Float, default=1.0, server_default=text("1"), nullable=False)
    rsi: Mapped[float] = mapped_column(Float)
    moving_average_status: Mapped[str] = mapped_column(String(24))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow_naive, index=True)


class CompanyFinancials(Base):
    """Latest normalised annual statements per ticker, saved so valuations do not re-fetch them."""

    __tablename__ = "company_financials"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ticker: Mapped[str] = mapped_column(String(24), unique=True, index=True)
    source: Mapped[str] = mapped_column(String(40))
    currency: Mapped[str] = mapped_column(String(12), default="")
    payload: Mapped[dict[str, object]] = mapped_column(JsonType)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow_naive)


class MinuteBar(Base):
    """Live minute bars written by the Kafka bar-store consumer. One row per ticker per minute."""

    __tablename__ = "minute_bars"
    # The natural key doubles as the idempotency key: a redelivered bar updates its row instead of adding one.
    __table_args__ = (UniqueConstraint("ticker", "minute", name="uq_minute_bars_ticker_minute"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ticker: Mapped[str] = mapped_column(String(24), index=True)
    minute: Mapped[datetime] = mapped_column(DateTime, index=True)
    open: Mapped[float] = mapped_column(Float)
    high: Mapped[float] = mapped_column(Float)
    low: Mapped[float] = mapped_column(Float)
    close: Mapped[float] = mapped_column(Float)
    volume: Mapped[int] = mapped_column(BigInteger)
    trade_count: Mapped[int] = mapped_column(Integer, default=0)
    vwap: Mapped[float] = mapped_column(Float)
    source: Mapped[str] = mapped_column(String(40))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow_naive)


class IntradayAlert(Base):
    """Intraday alerts written by the Kafka alert-store consumer. One row per alert id."""

    __tablename__ = "intraday_alerts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    alert_id: Mapped[str] = mapped_column(String(96), unique=True)
    ticker: Mapped[str] = mapped_column(String(24), index=True)
    minute: Mapped[datetime] = mapped_column(DateTime, index=True)
    code: Mapped[str] = mapped_column(String(40))
    label: Mapped[str] = mapped_column(String(80))
    detail: Mapped[str] = mapped_column(Text)
    impact: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow_naive)
