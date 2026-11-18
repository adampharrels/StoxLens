from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.schemas.valuation import AssumptionOut, DCFRequest, DCFResponse, HistoricalYearOut, ValuationInputsResponse
from app.services.dcf import DCFInputError
from app.services.fundamentals import (
    CompanyFinancials,
    FundamentalsUnavailableError,
    fetch_company_financials,
    load_company_financials,
    save_company_financials,
)
from app.services.market_data import MarketDataError, RateLimitError, TickerNotFoundError, public_market_data_error
from app.services.rate_limit import RateLimitExceeded, check_rate_limit
from app.services.valuation import (
    Assumption,
    InvalidAssumptionError,
    MissingAssumptionsError,
    default_assumptions,
    historical_years,
    value_company,
)

router = APIRouter()


def _assumptions_out(assumptions: dict[str, Assumption]) -> list[AssumptionOut]:
    return [AssumptionOut(**asdict(assumption)) for assumption in assumptions.values()]


def _inputs_response(ticker: str, financials: CompanyFinancials | None) -> ValuationInputsResponse:
    if financials is None:
        return ValuationInputsResponse(
            ticker=ticker.upper(),
            status="no_statements",
            message="No financial statements saved yet. Load them from the provider, or enter figures manually.",
            assumptions=_assumptions_out(default_assumptions(None)),
            history=[],
        )
    return ValuationInputsResponse(
        ticker=financials.ticker,
        status="ready",
        currency=financials.currency,
        source=financials.source,
        fetched_at=financials.fetched_at,
        assumptions=_assumptions_out(default_assumptions(financials)),
        history=[HistoricalYearOut(**asdict(year)) for year in historical_years(financials)],
    )


@router.get("/{ticker}/inputs", response_model=ValuationInputsResponse)
def get_valuation_inputs(ticker: str, db: Session | None = Depends(get_db)) -> ValuationInputsResponse:
    # Page loads read the saved statements only; refreshing them is an explicit, quota-using action.
    return _inputs_response(ticker, load_company_financials(db, ticker))


@router.post("/{ticker}/refresh", response_model=ValuationInputsResponse)
def refresh_valuation_inputs(ticker: str, request: Request, db: Session | None = Depends(get_db)) -> ValuationInputsResponse:
    client_host = request.client.host if request.client else "unknown"
    try:
        check_rate_limit(f"valuation-refresh:{client_host}:{ticker.upper()}")
    except RateLimitExceeded as exc:
        raise HTTPException(
            status_code=429,
            detail=f"Statement refresh limit reached. Try again in {exc.retry_after_seconds} seconds.",
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc

    try:
        financials = fetch_company_financials(ticker)
    except (FundamentalsUnavailableError, TickerNotFoundError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RateLimitError as exc:
        raise HTTPException(status_code=429, detail=public_market_data_error(exc)) from exc
    except MarketDataError as exc:
        raise HTTPException(status_code=502, detail=public_market_data_error(exc)) from exc

    save_company_financials(db, financials)
    return _inputs_response(ticker, financials)


@router.post("/{ticker}/dcf", response_model=DCFResponse)
def run_valuation(ticker: str, payload: DCFRequest, db: Session | None = Depends(get_db)) -> DCFResponse:
    financials = load_company_financials(db, ticker)
    try:
        valuation = value_company(financials, payload.overrides)
    except (MissingAssumptionsError, InvalidAssumptionError, DCFInputError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return DCFResponse(
        ticker=ticker.upper(),
        currency=financials.currency if financials else "",
        assumptions=_assumptions_out(valuation.assumptions),
        result=valuation.result,
    )
