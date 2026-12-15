from datetime import datetime

from pydantic import BaseModel


class IntradayAlertOut(BaseModel):
    alert_id: str
    ticker: str
    minute: datetime
    code: str
    label: str
    detail: str
    impact: int


class IntradayAlertsResponse(BaseModel):
    streaming_enabled: bool
    alerts: list[IntradayAlertOut]
