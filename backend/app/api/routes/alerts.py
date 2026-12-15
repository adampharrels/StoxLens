from datetime import UTC

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.schemas.alerts import IntradayAlertOut, IntradayAlertsResponse
from app.streaming.config import kafka_settings
from app.streaming.stores import recent_alerts

router = APIRouter()


@router.get("/intraday", response_model=IntradayAlertsResponse)
def get_intraday_alerts(
    since_hours: int = Query(default=24, ge=1, le=24 * 7),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session | None = Depends(get_db),
) -> IntradayAlertsResponse:
    # Alerts are written by the alert-store consumer; without Kafka or a database there are none.
    rows = recent_alerts(db, since_hours=since_hours, limit=limit) if db is not None else []
    return IntradayAlertsResponse(
        streaming_enabled=kafka_settings() is not None,
        alerts=[
            IntradayAlertOut(
                alert_id=row.alert_id,
                ticker=row.ticker,
                minute=row.minute.replace(tzinfo=UTC),
                code=row.code,
                label=row.label,
                detail=row.detail,
                impact=row.impact,
            )
            for row in rows
        ],
    )
