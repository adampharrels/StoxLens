from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.services.dcf import DCFResult


class AssumptionOut(BaseModel):
    key: str
    label: str
    value: float | int | bool | list[float] | None
    source: Literal["historical", "market", "default", "user", "missing"]
    note: str


class HistoricalYearOut(BaseModel):
    fiscal_year_end: str
    revenue: float
    revenue_growth: float | None
    operating_margin: float | None
    effective_tax_rate: float | None
    da_pct_revenue: float | None
    capex_pct_revenue: float | None
    nwc_pct_revenue: float | None


class ValuationInputsResponse(BaseModel):
    ticker: str
    status: Literal["ready", "no_statements"]
    message: str | None = None
    currency: str = ""
    source: str | None = None
    fetched_at: datetime | None = None
    assumptions: list[AssumptionOut]
    history: list[HistoricalYearOut]


class DCFRequest(BaseModel):
    overrides: dict[str, float | int | bool | list[float] | None] = Field(default_factory=dict)


class DCFResponse(BaseModel):
    ticker: str
    currency: str = ""
    assumptions: list[AssumptionOut]
    result: DCFResult
