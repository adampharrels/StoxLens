import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.routes import valuation as valuation_route
from app.main import app
from app.services import fundamentals
from app.services.fundamentals import CompanyFinancials, FundamentalsUnavailableError, parse_company_financials
from app.services.rate_limit import clear_rate_limits

FIXTURE = Path(__file__).parent / "fixtures" / "alphavantage_ibm.json"
client = TestClient(app)


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in ("DCF_RISK_FREE_RATE", "DCF_EQUITY_RISK_PREMIUM", "DCF_TERMINAL_GROWTH"):
        monkeypatch.delenv(name, raising=False)
    fundamentals._memory_financials.clear()
    clear_rate_limits()
    yield
    fundamentals._memory_financials.clear()
    clear_rate_limits()


def _ibm(ticker: str = "IBM") -> CompanyFinancials:
    return parse_company_financials(ticker, "IBM", json.loads(FIXTURE.read_text()))


def _sources(body: dict) -> dict[str, str]:
    return {item["key"]: item["source"] for item in body["assumptions"]}


def test_inputs_without_saved_statements_offer_manual_entry() -> None:
    response = client.get("/api/valuation/bhp.ax/inputs")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "no_statements"
    assert body["ticker"] == "BHP.AX"
    assert _sources(body)["base_revenue"] == "missing"
    assert body["history"] == []


def test_refresh_saves_statements_so_later_reads_skip_the_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake_fetch(ticker: str) -> CompanyFinancials:
        calls.append(ticker)
        return _ibm()

    monkeypatch.setattr(valuation_route, "fetch_company_financials", fake_fetch)

    refreshed = client.post("/api/valuation/ibm/refresh")
    read_back = client.get("/api/valuation/IBM/inputs")

    assert refreshed.status_code == 200
    assert calls == ["ibm"]
    assert read_back.json()["status"] == "ready"
    assert read_back.json()["currency"] == "USD"
    assert len(read_back.json()["history"]) == 4
    assert _sources(read_back.json())["ebit_margin"] == "historical"


def test_refresh_reports_uncovered_tickers_as_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_statements(ticker: str) -> CompanyFinancials:
        raise FundamentalsUnavailableError("Alpha Vantage has no annual statements for BHP.AUS.")

    monkeypatch.setattr(valuation_route, "fetch_company_financials", no_statements)

    response = client.post("/api/valuation/BHP.AX/refresh")

    assert response.status_code == 404
    assert "no annual statements" in response.json()["detail"]


def test_dcf_runs_on_saved_statements_with_user_overrides() -> None:
    fundamentals.save_company_financials(None, _ibm())

    response = client.post("/api/valuation/IBM/dcf", json={"overrides": {"terminal_growth": 0.02, "exit_multiple": 12}})

    assert response.status_code == 200
    body = response.json()
    assert body["currency"] == "USD"
    assert _sources(body)["terminal_growth"] == "user"
    assert body["result"]["terminal_value"]["exit_multiple"] == 12
    assert len(body["result"]["projection"]) == 5
    assert len(body["result"]["sensitivity"]["value_per_share"]) == 5
    assert body["result"]["bridge"]["value_per_share"] > 0


def test_dcf_without_statements_lists_the_missing_inputs() -> None:
    response = client.post("/api/valuation/BHP.AX/dcf", json={"overrides": {}})

    assert response.status_code == 422
    assert response.json()["detail"].startswith("Provide values for: Base revenue")


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"discount_rate": 0.1}, "Unknown assumption"),
        ({"terminal_growth": 0.2}, "must be greater than terminal growth"),
    ],
)
def test_dcf_rejects_invalid_assumptions(overrides: dict, message: str) -> None:
    fundamentals.save_company_financials(None, _ibm())

    response = client.post("/api/valuation/IBM/dcf", json={"overrides": overrides})

    assert response.status_code == 422
    assert message in response.json()["detail"]
