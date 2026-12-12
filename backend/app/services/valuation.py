"""Turn saved financial statements into labelled DCF assumptions, apply user overrides, and run the DCF.

Every assumption records where it came from (historical statements, market data, a default, the user, or
missing) and a plain-English note on how it was derived, so the valuation can be explained line by line.
"""

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from statistics import mean
from typing import Literal

from app.services.dcf import DCFInputs, DCFResult, run_dcf
from app.services.fundamentals import AnnualFinancials, CompanyFinancials

AssumptionSource = Literal["historical", "market", "default", "user", "missing"]
AssumptionValue = float | int | bool | list[float] | None

HISTORY_YEARS = 4  # Latest four annual reports, i.e. a three-year growth window.
DEFAULT_YEARS = 5
GROWTH_BOUNDS = (-0.10, 0.25)
TAX_BOUNDS = (0.0, 0.50)
COST_OF_DEBT_BOUNDS = (0.01, 0.15)
MIN_VALID_TAX_YEARS = 2

DEFAULT_TAX_RATE = 0.25
DEFAULT_BETA = 1.0
DEFAULT_COST_OF_DEBT = 0.06
DEFAULT_TERMINAL_GROWTH = 0.025

ASSUMPTION_LABELS: dict[str, str] = {
    "base_revenue": "Base revenue",
    "revenue_growth": "Revenue growth",
    "ebit_margin": "EBIT margin",
    "tax_rate": "Tax rate",
    "da_pct_revenue": "D&A (% of revenue)",
    "capex_pct_revenue": "Capex (% of revenue)",
    "nwc_pct_revenue": "Net working capital (% of revenue)",
    "risk_free_rate": "Risk-free rate",
    "beta": "Beta",
    "equity_risk_premium": "Equity risk premium",
    "pre_tax_cost_of_debt": "Pre-tax cost of debt",
    "market_cap": "Market capitalisation",
    "total_debt": "Total debt",
    "cash": "Cash and short-term investments",
    "shares_outstanding": "Shares outstanding",
    "terminal_growth": "Terminal growth",
    "exit_multiple": "Exit multiple (EV/EBITDA)",
    "years": "Projection years",
    "mid_year": "Mid-year convention",
}
OPTIONAL_ASSUMPTIONS = {"exit_multiple"}
PER_YEAR_ASSUMPTIONS = {"revenue_growth", "ebit_margin"}


class InvalidAssumptionError(ValueError):
    pass


class MissingAssumptionsError(ValueError):
    def __init__(self, keys: list[str]) -> None:
        self.keys = keys
        labels = ", ".join(ASSUMPTION_LABELS[key] for key in keys)
        super().__init__(f"Provide values for: {labels}.")


@dataclass(frozen=True)
class Assumption:
    key: str
    label: str
    value: AssumptionValue
    source: AssumptionSource
    note: str


@dataclass(frozen=True)
class HistoricalYear:
    fiscal_year_end: str
    revenue: float
    revenue_growth: float | None
    operating_margin: float | None
    effective_tax_rate: float | None
    da_pct_revenue: float | None
    capex_pct_revenue: float | None
    nwc_pct_revenue: float | None


@dataclass(frozen=True)
class Valuation:
    assumptions: dict[str, Assumption]
    result: DCFResult


def default_assumptions(financials: CompanyFinancials | None, *, years: int = DEFAULT_YEARS) -> dict[str, Assumption]:
    terminal_growth = _env_rate("DCF_TERMINAL_GROWTH", DEFAULT_TERMINAL_GROWTH)
    assumptions = {
        "risk_free_rate": _assumption(
            "risk_free_rate",
            _env_rate("DCF_RISK_FREE_RATE", 0.045),
            "default",
            "Placeholder. Use the current 10-year government bond yield in the company's currency.",
        ),
        "equity_risk_premium": _assumption(
            "equity_risk_premium",
            _env_rate("DCF_EQUITY_RISK_PREMIUM", 0.05),
            "default",
            "Long-run premium investors demand for holding equities over government bonds.",
        ),
        "terminal_growth": _assumption(
            "terminal_growth",
            terminal_growth,
            "default",
            "Long-run growth after the projection period; should not exceed nominal economic growth.",
        ),
        "exit_multiple": _assumption(
            "exit_multiple", None, "default", "Optional. Add an EV/EBITDA multiple to cross-check the terminal value."
        ),
        "years": _assumption("years", years, "default", "Length of the explicit forecast before the terminal value."),
        "mid_year": _assumption(
            "mid_year", False, "default", "Year-end discounting. Turn on to assume cash arrives evenly through the year."
        ),
    }
    if financials is None:
        for key in ASSUMPTION_LABELS:
            assumptions.setdefault(key, _assumption(key, None, "missing", "No financial statements saved; enter a value."))
        return _ordered(assumptions)

    window = financials.annual[:HISTORY_YEARS]
    latest = window[0]
    period = f"FY{window[-1].fiscal_year_end.year}–FY{latest.fiscal_year_end.year}"

    assumptions["base_revenue"] = _assumption(
        "base_revenue", latest.revenue, "historical", f"FY{latest.fiscal_year_end.year} revenue ({financials.source})."
    )
    assumptions["revenue_growth"] = _revenue_growth(window, years, terminal_growth)
    assumptions["ebit_margin"] = _average_ratio(
        "ebit_margin", window, lambda row: row.operating_income, f"Average operating margin {period}."
    )
    assumptions["tax_rate"] = _tax_rate(window)
    assumptions["da_pct_revenue"] = _average_ratio(
        "da_pct_revenue", window, lambda row: row.depreciation_amortization, f"Average D&A as a share of revenue {period}."
    )
    assumptions["capex_pct_revenue"] = _average_ratio(
        "capex_pct_revenue", window, lambda row: row.capex, f"Average capex as a share of revenue {period}."
    )
    assumptions["nwc_pct_revenue"] = _average_ratio(
        "nwc_pct_revenue",
        window,
        lambda row: row.operating_working_capital,
        f"Average (receivables + inventory - payables) as a share of revenue {period}.",
    )
    assumptions["pre_tax_cost_of_debt"] = _cost_of_debt(window)
    assumptions["total_debt"] = _present_or_missing(
        "total_debt", latest.total_debt, "historical", f"FY{latest.fiscal_year_end.year} balance sheet."
    )
    assumptions["cash"] = _present_or_missing("cash", latest.cash, "historical", f"FY{latest.fiscal_year_end.year} balance sheet.")

    market_note = f"{financials.source} company overview."
    if financials.market_currency and financials.currency and financials.market_currency != financials.currency:
        market_note += (
            f" Quoted in {financials.market_currency} but statements are in {financials.currency}; convert before relying on it."
        )
    assumptions["market_cap"] = _present_or_missing("market_cap", financials.market_cap, "market", market_note)
    assumptions["shares_outstanding"] = _present_or_missing(
        "shares_outstanding", financials.shares_outstanding, "market", market_note
    )
    if financials.beta is not None and financials.beta > 0:
        assumptions["beta"] = _assumption("beta", financials.beta, "market", market_note)
    else:
        assumptions["beta"] = _assumption("beta", DEFAULT_BETA, "default", "Provider beta unavailable; 1.0 is the market average.")
    return _ordered(assumptions)


def apply_overrides(
    financials: CompanyFinancials | None, overrides: Mapping[str, AssumptionValue]
) -> dict[str, Assumption]:
    unknown = sorted(set(overrides) - set(ASSUMPTION_LABELS))
    if unknown:
        raise InvalidAssumptionError(f"Unknown assumption(s): {', '.join(unknown)}.")
    cleaned = {key: _coerce(key, value) for key, value in overrides.items()}

    # The projection length shapes the default growth path, so rebuild defaults before other overrides.
    years = cleaned.get("years")
    assumptions = default_assumptions(financials, years=years if isinstance(years, int) else DEFAULT_YEARS)
    for key, value in cleaned.items():
        if value is None and key not in OPTIONAL_ASSUMPTIONS:
            continue
        assumptions[key] = replace(assumptions[key], value=value, source="user", note="Entered by the user.")
    return assumptions


def _coerce(key: str, value: AssumptionValue) -> AssumptionValue:
    label = ASSUMPTION_LABELS[key]
    if value is None:
        return None
    if key == "mid_year":
        if not isinstance(value, bool):
            raise InvalidAssumptionError(f"{label} must be true or false.")
        return value
    if isinstance(value, bool):
        raise InvalidAssumptionError(f"{label} must be a number.")
    if key == "years":
        if isinstance(value, list) or int(value) != value:
            raise InvalidAssumptionError(f"{label} must be a whole number.")
        return int(value)
    if isinstance(value, list):
        if key not in PER_YEAR_ASSUMPTIONS:
            raise InvalidAssumptionError(f"{label} takes a single value, not one per year.")
        return [float(item) for item in value]
    return float(value)


def build_dcf_inputs(assumptions: Mapping[str, Assumption]) -> DCFInputs:
    missing = [
        key for key, assumption in assumptions.items() if assumption.value is None and key not in OPTIONAL_ASSUMPTIONS
    ]
    if missing:
        raise MissingAssumptionsError(missing)
    values = {key: assumption.value for key, assumption in assumptions.items()}
    return DCFInputs(**values)  # type: ignore[arg-type]


def value_company(financials: CompanyFinancials | None, overrides: Mapping[str, AssumptionValue]) -> Valuation:
    assumptions = apply_overrides(financials, overrides)
    return Valuation(assumptions=assumptions, result=run_dcf(build_dcf_inputs(assumptions)))


def historical_years(financials: CompanyFinancials | None) -> list[HistoricalYear]:
    if financials is None:
        return []
    rows = financials.annual[:HISTORY_YEARS]
    history: list[HistoricalYear] = []
    for index, row in enumerate(rows):
        prior = rows[index + 1] if index + 1 < len(rows) else None
        history.append(
            HistoricalYear(
                fiscal_year_end=row.fiscal_year_end.isoformat(),
                revenue=row.revenue,
                revenue_growth=row.revenue / prior.revenue - 1 if prior else None,
                operating_margin=_ratio(row.operating_income, row.revenue),
                effective_tax_rate=_effective_tax_rate(row),
                da_pct_revenue=_ratio(row.depreciation_amortization, row.revenue),
                capex_pct_revenue=_ratio(row.capex, row.revenue),
                nwc_pct_revenue=_ratio(row.operating_working_capital, row.revenue),
            )
        )
    return history


def _assumption(key: str, value: AssumptionValue, source: AssumptionSource, note: str) -> Assumption:
    return Assumption(key=key, label=ASSUMPTION_LABELS[key], value=value, source=source, note=note)


def _present_or_missing(key: str, value: float | None, source: AssumptionSource, note: str) -> Assumption:
    if value is None:
        return _assumption(key, None, "missing", "Not reported by the provider; enter a value.")
    return _assumption(key, value, source, note)


def _ordered(assumptions: dict[str, Assumption]) -> dict[str, Assumption]:
    return {key: assumptions[key] for key in ASSUMPTION_LABELS}


def _env_rate(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def _ratio(numerator: float | None, denominator: float) -> float | None:
    return numerator / denominator if numerator is not None and denominator else None


def _average_ratio(
    key: str, window: list[AnnualFinancials], numerator: Callable[[AnnualFinancials], float | None], note: str
) -> Assumption:
    ratios = [ratio for row in window if (ratio := _ratio(numerator(row), row.revenue)) is not None]
    if not ratios:
        return _assumption(key, None, "missing", "Not reported by the provider; enter a value.")
    years_used = f" ({len(ratios)} of {len(window)} years reported)" if len(ratios) < len(window) else ""
    return _assumption(key, mean(ratios), "historical", note + years_used)


def _revenue_growth(window: list[AnnualFinancials], years: int, terminal_growth: float) -> Assumption:
    latest, oldest = window[0], window[-1]
    span = len(window) - 1
    cagr = (latest.revenue / oldest.revenue) ** (1 / span) - 1
    start = min(max(cagr, GROWTH_BOUNDS[0]), GROWTH_BOUNDS[1])
    # Fade linearly from recent growth to terminal growth, so year N lands where the perpetuity takes over.
    path = [start + (terminal_growth - start) * step / max(years - 1, 1) for step in range(years)]
    note = (
        f"{span}-year revenue CAGR of {cagr:.1%} (FY{oldest.fiscal_year_end.year}–FY{latest.fiscal_year_end.year}), "
        f"fading to {terminal_growth:.1%} terminal growth by year {years}."
    )
    if start != cagr:
        note += f" CAGR capped at {start:.0%} to keep the forecast plausible."
    return _assumption("revenue_growth", path, "historical", note)


def _effective_tax_rate(row: AnnualFinancials) -> float | None:
    if row.income_tax is None or row.pretax_income is None or row.pretax_income <= 0:
        return None
    return row.income_tax / row.pretax_income


def _tax_rate(window: list[AnnualFinancials]) -> Assumption:
    rates = [rate for row in window if (rate := _effective_tax_rate(row)) is not None]
    valid = [rate for rate in rates if TAX_BOUNDS[0] <= rate <= TAX_BOUNDS[1]]
    if len(valid) >= MIN_VALID_TAX_YEARS:
        excluded = len(window) - len(valid)
        note = f"Average effective tax rate over {len(valid)} of {len(window)} years"
        note += f" ({excluded} excluded: loss-making or outside 0–50%)." if excluded else "."
        return _assumption("tax_rate", mean(valid), "historical", note)
    return _assumption(
        "tax_rate",
        DEFAULT_TAX_RATE,
        "default",
        f"Only {len(valid)} of {len(window)} years had an effective tax rate between 0% and 50% "
        "(one-off tax benefits or losses distort it), so a normalised 25% is used.",
    )


def _cost_of_debt(window: list[AnnualFinancials]) -> Assumption:
    latest = window[0]
    debts = [row.total_debt for row in window[:2] if row.total_debt]
    if latest.interest_expense and debts:
        rate = latest.interest_expense / mean(debts)
        if COST_OF_DEBT_BOUNDS[0] <= rate <= COST_OF_DEBT_BOUNDS[1]:
            return _assumption(
                "pre_tax_cost_of_debt",
                rate,
                "historical",
                f"FY{latest.fiscal_year_end.year} interest expense divided by average total debt.",
            )
    return _assumption(
        "pre_tax_cost_of_debt",
        DEFAULT_COST_OF_DEBT,
        "default",
        "Interest expense and debt did not give a plausible rate (1–15%); using a 6% placeholder.",
    )
