import json
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from app.services.dcf import run_dcf
from app.services.fundamentals import AnnualFinancials, CompanyFinancials, parse_company_financials
from app.services.valuation import (
    InvalidAssumptionError,
    MissingAssumptionsError,
    apply_overrides,
    build_dcf_inputs,
    default_assumptions,
    historical_years,
    value_company,
)

FIXTURE = Path(__file__).parent / "fixtures" / "alphavantage_ibm.json"


@pytest.fixture(autouse=True)
def _no_env_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("DCF_RISK_FREE_RATE", "DCF_EQUITY_RISK_PREMIUM", "DCF_TERMINAL_GROWTH"):
        monkeypatch.delenv(name, raising=False)


def _ibm() -> CompanyFinancials:
    return parse_company_financials("IBM", "IBM", json.loads(FIXTURE.read_text()))


def _year(year: int, revenue: float, **overrides: float | None) -> AnnualFinancials:
    values: dict = {
        "fiscal_year_end": date(year, 12, 31),
        "revenue": revenue,
        "operating_income": revenue * 0.2,
        "depreciation_amortization": revenue * 0.05,
        "pretax_income": revenue * 0.2,
        "income_tax": revenue * 0.2 * 0.3,
        "interest_expense": 5.0,
        "capex": revenue * 0.06,
        "receivables": revenue * 0.1,
        "inventory": 0.0,
        "accounts_payable": 0.0,
        "total_debt": 100.0,
        "cash": 50.0,
    }
    values.update(overrides)
    return AnnualFinancials(**values)


def _company(annual: list[AnnualFinancials], **overrides: object) -> CompanyFinancials:
    company = CompanyFinancials(
        ticker="TEST",
        currency="USD",
        annual=annual,
        beta=1.1,
        shares_outstanding=10.0,
        market_cap=1_000.0,
        market_currency="USD",
        source="Alpha Vantage",
        fetched_at=datetime(2026, 11, 1, tzinfo=UTC),
    )
    return replace(company, **overrides)  # type: ignore[arg-type]


def test_ibm_defaults_come_from_statements_with_explained_sources() -> None:
    assumptions = default_assumptions(_ibm())

    growth = assumptions["revenue_growth"]
    # (67,536 / 60,530) ^ (1/3) - 1, fading linearly to 2.5% terminal growth in year 5
    assert growth.value == pytest.approx([0.03718, 0.03413, 0.03109, 0.02804, 0.025], abs=1e-5)
    assert growth.source == "historical"
    assert "3-year revenue CAGR of 3.7%" in growth.note

    # Only FY2023 had a tax rate between 0% and 50%, so the normalised default is used.
    assert assumptions["tax_rate"].value == 0.25
    assert assumptions["tax_rate"].source == "default"
    assert "Only 1 of 4 years" in assumptions["tax_rate"].note

    # FY2025 interest expense / average of FY2025 and FY2024 debt
    assert assumptions["pre_tax_cost_of_debt"].value == pytest.approx(1_935 / ((67_154 + 58_396) / 2))
    assert assumptions["beta"].source == "market"
    assert assumptions["risk_free_rate"].source == "default"
    assert list(assumptions) == list(default_assumptions(None))  # stable order for the UI


def test_ibm_valuation_runs_end_to_end() -> None:
    valuation = value_company(_ibm(), {})

    assert valuation.result.bridge.value_per_share == pytest.approx(209.36, abs=0.01)
    assert valuation.result == run_dcf(build_dcf_inputs(valuation.assumptions))


def test_historical_table_shows_the_ratios_behind_the_defaults() -> None:
    history = historical_years(_ibm())

    assert [row.fiscal_year_end for row in history] == ["2025-12-31", "2024-12-31", "2023-12-31", "2022-12-31"]
    assert history[0].revenue_growth == pytest.approx(67_536 / 62_753 - 1)
    assert history[0].effective_tax_rate == pytest.approx(-242 / 10_328)
    assert history[-1].revenue_growth is None  # no prior year inside the window


def test_extreme_growth_is_capped_and_says_so() -> None:
    company = _company([_year(2025, 400.0), _year(2024, 200.0), _year(2023, 100.0)])

    growth = default_assumptions(company)["revenue_growth"]

    assert growth.value[0] == pytest.approx(0.25)  # type: ignore[index]
    assert "CAGR of 100.0%" in growth.note
    assert "capped at 25%" in growth.note


def test_effective_tax_rate_is_used_when_enough_years_are_plausible() -> None:
    company = _company([_year(2025, 120.0), _year(2024, 110.0), _year(2023, 100.0, pretax_income=-5.0)])

    tax = default_assumptions(company)["tax_rate"]

    assert tax.value == pytest.approx(0.30)
    assert tax.source == "historical"
    assert "2 of 3 years (1 excluded" in tax.note


def test_implausible_cost_of_debt_and_missing_beta_fall_back_to_defaults() -> None:
    company = _company([_year(2025, 120.0, interest_expense=40.0), _year(2024, 110.0)], beta=None)

    assumptions = default_assumptions(company)

    assert assumptions["pre_tax_cost_of_debt"].value == 0.06  # 40 / 100 = 40% is not plausible
    assert assumptions["pre_tax_cost_of_debt"].source == "default"
    assert assumptions["beta"].value == 1.0
    assert assumptions["beta"].source == "default"


def test_currency_mismatch_is_called_out_on_market_values() -> None:
    company = _company([_year(2025, 120.0), _year(2024, 110.0)], market_currency="AUD")

    assert "Quoted in AUD but statements are in USD" in default_assumptions(company)["market_cap"].note


def test_without_statements_company_figures_are_missing_but_market_defaults_remain() -> None:
    assumptions = default_assumptions(None)

    assert assumptions["base_revenue"].source == "missing"
    assert assumptions["risk_free_rate"].value == 0.045
    with pytest.raises(MissingAssumptionsError, match="Provide values for: Base revenue, Revenue growth"):
        build_dcf_inputs(assumptions)


def test_manual_entry_values_a_company_the_provider_does_not_cover() -> None:
    overrides = {
        "base_revenue": 100.0,
        "revenue_growth": 0.10,
        "ebit_margin": 0.20,
        "tax_rate": 0.25,
        "da_pct_revenue": 0.05,
        "capex_pct_revenue": 0.06,
        "nwc_pct_revenue": 0.10,
        "beta": 1.2,
        "pre_tax_cost_of_debt": 0.05,
        "market_cap": 800.0,
        "total_debt": 0.0,
        "cash": 20.0,
        "shares_outstanding": 10.0,
        "risk_free_rate": 0.04,
        "terminal_growth": 0.02,
        "years": 2,
    }

    valuation = value_company(None, overrides)

    # Same inputs as the hand-calculated example in test_dcf.py
    assert valuation.result.bridge.value_per_share == pytest.approx(21.309091, rel=1e-6)
    assert valuation.assumptions["base_revenue"].source == "user"


def test_overriding_years_rebuilds_the_default_growth_path() -> None:
    assumptions = apply_overrides(_ibm(), {"years": 3})

    assert len(assumptions["revenue_growth"].value) == 3  # type: ignore[arg-type]
    assert assumptions["years"].source == "user"
    assert assumptions["revenue_growth"].source == "historical"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"discount_rate": 0.1}, "Unknown assumption"),
        ({"years": 2.5}, "whole number"),
        ({"mid_year": 1}, "true or false"),
        ({"beta": True}, "must be a number"),
        ({"beta": [1.0, 1.1]}, "single value"),
    ],
)
def test_invalid_overrides_are_rejected(overrides: dict, message: str) -> None:
    with pytest.raises(InvalidAssumptionError, match=message):
        apply_overrides(_ibm(), overrides)
