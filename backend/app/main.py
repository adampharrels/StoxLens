import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

load_dotenv(Path(__file__).resolve().parents[2] / ".env")

from app.api.routes import alerts, candles, chart, compare, news, reports, research, triage, valuation, watchlist
from app.db.session import init_db
from app.streaming.config import kafka_settings


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    init_db()
    hub = None
    settings = kafka_settings()
    if settings is not None:
        # With Kafka configured, live chart tabs read from Kafka instead of each opening an Alpaca connection.
        from confluent_kafka import Consumer

        from app.streaming.gateway import BarHub, gateway_consumer_config, set_hub

        hub = BarHub(lambda: Consumer(gateway_consumer_config(settings)), settings.bars_topic)
        await hub.start()
        set_hub(hub)
    try:
        yield
    finally:
        if hub is not None:
            from app.streaming.gateway import set_hub

            set_hub(None)
            await hub.stop()


app = FastAPI(title="StoxLens", version="0.1.0", lifespan=lifespan)


def _cors_origins() -> list[str]:
    configured = os.getenv("CORS_ORIGINS")
    if configured:
        return [origin.strip() for origin in configured.split(",") if origin.strip()]
    return [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:3001",
        "http://127.0.0.1:3001",
    ]


app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


app.include_router(research.router, prefix="/api/research", tags=["research"])
app.include_router(chart.router, prefix="/api/chart", tags=["chart"])
app.include_router(reports.router, prefix="/api/reports", tags=["reports"])
app.include_router(watchlist.router, prefix="/api/watchlist", tags=["watchlist"])
app.include_router(compare.router, prefix="/api/compare", tags=["compare"])
app.include_router(triage.router, prefix="/api/triage", tags=["triage"])
app.include_router(news.router, prefix="/api/news", tags=["news"])
app.include_router(valuation.router, prefix="/api/valuation", tags=["valuation"])
app.include_router(alerts.router, prefix="/api/alerts", tags=["alerts"])
app.include_router(candles.router, prefix="/ws", tags=["candles"])
