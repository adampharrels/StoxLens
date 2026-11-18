"""Annual financial statements for DCF inputs.

Fetches the income statement, balance sheet, cash flow statement and company overview from Alpha Vantage,
normalises the fields a DCF needs, and saves them so later valuations read the saved copy. Statements only
change quarterly, and a refresh costs four requests against a 25-per-day free quota.
"""

from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy.orm import Session

from app.db import models
from app.services.market_data import MarketDataError, _alphavantage_api_key, _alphavantage_symbol, _get_alphavantage_payload

SOURCE = "Alpha Vantage"
STATEMENT_FUNCTIONS = ("INCOME_STATEMENT", "BALANCE_SHEET", "CASH_FLOW")
MIN_ANNUAL_REPORTS = 2

_memory_financials: dict[str, dict[str, Any]] = {}


class FundamentalsUnavailableError(MarketDataError):
    """The provider has no usable statements for this ticker; the user can still enter figures manually."""


@dataclass(frozen=True)
class AnnualFinancials:
    fiscal_year_end: date
    revenue: float
    operating_income: float | None
    depreciation_amortization: float | None
    pretax_income: float | None
    income_tax: float | None
    interest_expense: float | None
    capex: float | None
    receivables: float | None
    inventory: float | None
    accounts_payable: float | None
    total_debt: float | None
    cash: float | None

    @property
    def operating_working_capital(self) -> float | None:
        # Operating NWC excludes cash and debt: those are handled in the equity bridge, not the cash flows.
        parts = (self.receivables, self.inventory, self.accounts_payable)
        if all(part is None for part in parts):
            return None
        return (self.receivables or 0.0) + (self.inventory or 0.0) - (self.accounts_payable or 0.0)


@dataclass(frozen=True)
class CompanyFinancials:
    ticker: str
    currency: str
    # Newest first.
    annual: list[AnnualFinancials]
    beta: float | None
    shares_outstanding: float | None
    market_cap: float | None
    market_currency: str
    source: str
    fetched_at: datetime


def fetch_company_financials(ticker: str) -> CompanyFinancials:
    api_key = _alphavantage_api_key()
    if not api_key:
        raise FundamentalsUnavailableError("Set ALPHAVANTAGE_API_KEY to load financial statements, or enter figures manually.")

    symbol = _alphavantage_symbol(ticker.upper())
    payloads = {
        function: _get_alphavantage_payload({"function": function, "symbol": symbol, "apikey": api_key})
        for function in (*STATEMENT_FUNCTIONS, "OVERVIEW")
    }
    return parse_company_financials(ticker, symbol, payloads)


def parse_company_financials(ticker: str, symbol: str, payloads: dict[str, dict[str, Any]]) -> CompanyFinancials:
    reports = {function: _annual_reports_by_date(payloads.get(function, {})) for function in STATEMENT_FUNCTIONS}
    income = reports["INCOME_STATEMENT"]
    if not income:
        raise FundamentalsUnavailableError(
            f"{SOURCE} has no annual statements for {symbol}. Coverage is mostly US-listed companies; "
            "enter the figures manually instead."
        )

    annual: list[AnnualFinancials] = []
    currency = ""
    for fiscal_date in sorted(income, reverse=True):
        income_row = income[fiscal_date]
        balance_row = reports["BALANCE_SHEET"].get(fiscal_date, {})
        cash_row = reports["CASH_FLOW"].get(fiscal_date, {})
        revenue = _number(income_row, "totalRevenue")
        if revenue is None or revenue <= 0:
            continue
        currency = currency or str(income_row.get("reportedCurrency") or "")
        capex = _number(cash_row, "capitalExpenditures")
        annual.append(
            AnnualFinancials(
                fiscal_year_end=date.fromisoformat(fiscal_date),
                revenue=revenue,
                operating_income=_number(income_row, "operatingIncome", "ebit"),
                depreciation_amortization=_coalesce(
                    _number(income_row, "depreciationAndAmortization"),
                    _number(cash_row, "depreciationDepletionAndAmortization"),
                ),
                pretax_income=_number(income_row, "incomeBeforeTax"),
                income_tax=_number(income_row, "incomeTaxExpense"),
                interest_expense=_number(income_row, "interestExpense"),
                # Providers report capex as a positive or negative outflow; the DCF wants the size of it.
                capex=abs(capex) if capex is not None else None,
                receivables=_number(balance_row, "currentNetReceivables"),
                inventory=_number(balance_row, "inventory"),
                accounts_payable=_number(balance_row, "currentAccountsPayable"),
                total_debt=_total_debt(balance_row),
                cash=_number(balance_row, "cashAndShortTermInvestments", "cashAndCashEquivalentsAtCarryingValue"),
            )
        )

    if len(annual) < MIN_ANNUAL_REPORTS:
        raise FundamentalsUnavailableError(
            f"{SOURCE} returned {len(annual)} usable annual report(s) for {symbol}; at least {MIN_ANNUAL_REPORTS} "
            "are needed to estimate growth. Enter the figures manually instead."
        )

    overview = payloads.get("OVERVIEW", {})
    latest_balance = reports["BALANCE_SHEET"].get(annual[0].fiscal_year_end.isoformat(), {})
    return CompanyFinancials(
        ticker=ticker.upper(),
        currency=currency,
        annual=annual,
        beta=_number(overview, "Beta"),
        shares_outstanding=_coalesce(
            _number(overview, "SharesOutstanding"), _number(latest_balance, "commonStockSharesOutstanding")
        ),
        market_cap=_number(overview, "MarketCapitalization"),
        market_currency=str(overview.get("Currency") or currency),
        source=SOURCE,
        fetched_at=datetime.now(UTC),
    )


def save_company_financials(db: Session | None, financials: CompanyFinancials) -> None:
    payload = _to_payload(financials)
    if db is None:
        _memory_financials[financials.ticker] = payload
        return

    row = db.query(models.CompanyFinancials).filter(models.CompanyFinancials.ticker == financials.ticker).first()
    if row is None:
        row = models.CompanyFinancials(ticker=financials.ticker)
        db.add(row)
    row.source = financials.source
    row.currency = financials.currency
    row.payload = payload
    row.fetched_at = financials.fetched_at.replace(tzinfo=None)
    db.commit()


def load_company_financials(db: Session | None, ticker: str) -> CompanyFinancials | None:
    key = ticker.upper()
    if db is None:
        payload = _memory_financials.get(key)
    else:
        row = db.query(models.CompanyFinancials).filter(models.CompanyFinancials.ticker == key).first()
        payload = row.payload if row else None
    return _from_payload(payload) if payload else None


def _annual_reports_by_date(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    reports = payload.get("annualReports") or []
    return {str(report["fiscalDateEnding"]): report for report in reports if report.get("fiscalDateEnding")}


def _number(row: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        value = row.get(key)
        if value in (None, "", "None", "N/A", "-"):
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return None


def _coalesce(*values: float | None) -> float | None:
    return next((value for value in values if value is not None), None)


def _total_debt(balance_row: dict[str, Any]) -> float | None:
    total = _number(balance_row, "shortLongTermDebtTotal")
    if total is not None:
        return total
    long_term = _number(balance_row, "longTermDebt")
    short_term = _number(balance_row, "shortTermDebt")
    if long_term is None and short_term is None:
        return None
    return (long_term or 0.0) + (short_term or 0.0)


def _to_payload(financials: CompanyFinancials) -> dict[str, Any]:
    payload = asdict(financials)
    payload["fetched_at"] = financials.fetched_at.isoformat()
    payload["annual"] = [{**row, "fiscal_year_end": row["fiscal_year_end"].isoformat()} for row in payload["annual"]]
    return payload


def _from_payload(payload: dict[str, Any]) -> CompanyFinancials:
    annual = [AnnualFinancials(**{**row, "fiscal_year_end": date.fromisoformat(row["fiscal_year_end"])}) for row in payload["annual"]]
    fetched_at = datetime.fromisoformat(payload["fetched_at"])
    return CompanyFinancials(
        **{**payload, "annual": annual, "fetched_at": fetched_at if fetched_at.tzinfo else fetched_at.replace(tzinfo=UTC)}
    )
