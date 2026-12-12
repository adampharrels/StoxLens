import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.models import Base
from app.services import fundamentals
from app.services.fundamentals import (
    FundamentalsUnavailableError,
    fetch_company_financials,
    load_company_financials,
    parse_company_financials,
    save_company_financials,
)

FIXTURE = Path(__file__).parent / "fixtures" / "alphavantage_ibm.json"


def _payloads() -> dict:
    # Real Alpha Vantage responses for IBM (demo key), trimmed to the fields StoxLens reads.
    return json.loads(FIXTURE.read_text())


def test_parses_real_alphavantage_statements_newest_first() -> None:
    financials = parse_company_financials("ibm", "IBM", _payloads())
    latest = financials.annual[0]

    assert financials.ticker == "IBM"
    assert financials.currency == "USD"
    assert [row.fiscal_year_end.year for row in financials.annual] == [2025, 2024, 2023, 2022, 2021]
    assert latest.revenue == 67_536_000_000
    # Operating income, not the provider's "ebit" field, which includes non-operating items.
    assert latest.operating_income == 12_492_000_000
    assert latest.capex == 1_091_000_000
    assert latest.total_debt == 67_154_000_000
    assert latest.cash == 13_641_000_000
    # Receivables 17,639 + inventory 1,220 - payables 4,756
    assert latest.operating_working_capital == 14_103_000_000
    # IBM booked a tax benefit in FY2025, so the raw tax line is negative.
    assert latest.income_tax == -242_000_000
    assert financials.beta == pytest.approx(0.764)
    assert financials.shares_outstanding == 945_121_000
    assert financials.market_cap == 229_201_248_000


def test_empty_provider_response_points_to_manual_entry() -> None:
    with pytest.raises(FundamentalsUnavailableError, match="enter the figures manually"):
        parse_company_financials("BHP.AX", "BHP.AUS", {"INCOME_STATEMENT": {}, "OVERVIEW": {}})


def test_one_usable_year_is_not_enough_to_estimate_growth() -> None:
    payloads = _payloads()
    payloads["INCOME_STATEMENT"]["annualReports"] = payloads["INCOME_STATEMENT"]["annualReports"][:1]

    with pytest.raises(FundamentalsUnavailableError, match="at least 2"):
        parse_company_financials("IBM", "IBM", payloads)


def test_falls_back_to_alternative_fields_when_primary_ones_are_missing() -> None:
    payloads = _payloads()
    income = payloads["INCOME_STATEMENT"]["annualReports"][0]
    balance = payloads["BALANCE_SHEET"]["annualReports"][0]
    cash_flow = payloads["CASH_FLOW"]["annualReports"][0]
    income["depreciationAndAmortization"] = "None"
    balance["shortLongTermDebtTotal"] = "None"
    cash_flow["capitalExpenditures"] = "-1091000000"
    payloads["OVERVIEW"]["SharesOutstanding"] = "None"

    latest_financials = parse_company_financials("IBM", "IBM", payloads)
    latest = latest_financials.annual[0]

    assert latest.depreciation_amortization == 5_021_000_000  # cash flow statement D&A
    assert latest.total_debt == 54_836_000_000 + 7_224_000_000  # long-term + short-term debt
    assert latest.capex == 1_091_000_000  # sign normalised
    assert latest_financials.shares_outstanding == 948_700_000  # balance sheet share count


def test_fetch_requires_an_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALPHAVANTAGE_API_KEY", raising=False)
    monkeypatch.delenv("ALPHA_VANTAGE_API_KEY", raising=False)

    with pytest.raises(FundamentalsUnavailableError, match="ALPHAVANTAGE_API_KEY"):
        fetch_company_financials("IBM")


def test_fetch_requests_each_statement_with_the_provider_symbol(monkeypatch: pytest.MonkeyPatch) -> None:
    requested: list[tuple[str, str]] = []
    payloads = _payloads()

    def fake_payload(params: dict[str, str]) -> dict:
        requested.append((params["function"], params["symbol"]))
        return payloads[params["function"]]

    monkeypatch.setenv("ALPHAVANTAGE_API_KEY", "test")
    monkeypatch.setattr(fundamentals, "_get_alphavantage_payload", fake_payload)

    financials = fetch_company_financials("CBA.AX")

    assert financials.ticker == "CBA.AX"
    assert requested == [
        ("INCOME_STATEMENT", "CBA.AUS"),
        ("BALANCE_SHEET", "CBA.AUS"),
        ("CASH_FLOW", "CBA.AUS"),
        ("OVERVIEW", "CBA.AUS"),
    ]


def test_saved_financials_round_trip_in_memory() -> None:
    financials = parse_company_financials("IBM", "IBM", _payloads())
    fundamentals._memory_financials.clear()
    try:
        save_company_financials(None, financials)
        assert load_company_financials(None, "ibm") == financials
        assert load_company_financials(None, "MSFT") is None
    finally:
        fundamentals._memory_financials.clear()


def test_saved_financials_round_trip_through_the_database() -> None:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    financials = parse_company_financials("IBM", "IBM", _payloads())

    with Session(engine) as db:
        save_company_financials(db, financials)
        save_company_financials(db, financials)  # a refresh updates the row instead of duplicating it
        loaded = load_company_financials(db, "IBM")

    assert loaded == financials
