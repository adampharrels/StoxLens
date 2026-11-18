"""Unlevered discounted cash flow (DCF) valuation engine.

Pure functions only: no provider calls, no database. Callers supply assumptions; the engine returns
every intermediate number so the UI can show how the value was built, not just the final answer.

Method
------
1. Project unlevered free cash flow (UFCF) for N years:
       UFCF = EBIT x (1 - tax) + D&A - capex - change in net working capital
   "Unlevered" means before interest: cash available to *all* capital providers, debt and equity.
   That is why it is discounted at WACC rather than the cost of equity.

2. Discount at the weighted average cost of capital (WACC):
       cost of equity = risk-free rate + beta x equity risk premium            (CAPM)
       WACC = E/(D+E) x cost of equity + D/(D+E) x cost of debt x (1 - tax)
   Interest is tax-deductible, hence the (1 - tax) on debt. Weights use market values.

3. Terminal value (TV) for every year after N, by perpetuity growth (Gordon growth):
       TV = UFCF_N x (1 + g) / (WACC - g)
   Only valid when WACC > g; otherwise the series never converges.

4. Enterprise value (EV) = PV(projected UFCF) + PV(TV). EV values the operating business.

5. Equity value = EV - net debt, where net debt = debt - cash. Lenders are paid before shareholders.
   Value per share = equity value / shares outstanding.

Mid-year convention
-------------------
By default cash flows are assumed to arrive at year end. With ``mid_year=True`` they arrive mid-year,
so year t is discounted over t - 0.5 periods. The perpetuity-growth TV is discounted over N - 0.5
periods for the same reason: it is the value of mid-year flows from year N + 1 onward. An exit-multiple
TV is a sale price at the end of year N, so the cross-check converts between the two timings.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

TERMINAL_VALUE_SHARE_WARNING = 0.75
TERMINAL_GROWTH_WARNING = 0.04
DEFAULT_WACC_STEPS = (-0.01, -0.005, 0.0, 0.005, 0.01)
DEFAULT_GROWTH_STEPS = (-0.005, -0.0025, 0.0, 0.0025, 0.005)


class DCFInputError(ValueError):
    """Assumptions that make the valuation mathematically invalid."""


@dataclass(frozen=True)
class DCFInputs:
    # Operating assumptions. Growth and margin take one value for every year or one value per year.
    base_revenue: float
    revenue_growth: float | Sequence[float]
    ebit_margin: float | Sequence[float]
    tax_rate: float
    da_pct_revenue: float
    capex_pct_revenue: float
    # Net working capital as a % of revenue; the cash cost is the *change* in NWC as revenue grows.
    nwc_pct_revenue: float
    # Cost of capital.
    risk_free_rate: float
    beta: float
    equity_risk_premium: float
    pre_tax_cost_of_debt: float
    # Capital structure, at market values.
    market_cap: float
    total_debt: float
    cash: float
    shares_outstanding: float
    # Terminal value.
    terminal_growth: float
    exit_multiple: float | None = None
    years: int = 5
    mid_year: bool = False


@dataclass(frozen=True)
class ProjectionYear:
    year: int
    revenue: float
    revenue_growth: float
    ebit: float
    ebit_margin: float
    taxes: float
    nopat: float
    da: float
    ebitda: float
    capex: float
    change_in_nwc: float
    ufcf: float
    discount_period: float
    discount_factor: float
    pv_ufcf: float


@dataclass(frozen=True)
class WaccBreakdown:
    cost_of_equity: float
    after_tax_cost_of_debt: float
    equity_weight: float
    debt_weight: float
    wacc: float


@dataclass(frozen=True)
class TerminalValue:
    growth_rate: float
    value: float
    discount_period: float
    present_value: float
    # Cross-checks between the two terminal value methods, measured at the end of year N.
    implied_exit_multiple: float | None
    exit_multiple: float | None
    exit_multiple_value: float | None
    exit_multiple_implied_growth: float | None


@dataclass(frozen=True)
class EquityBridge:
    pv_ufcf: float
    pv_terminal_value: float
    enterprise_value: float
    total_debt: float
    cash: float
    net_debt: float
    equity_value: float
    shares_outstanding: float
    value_per_share: float
    terminal_value_share: float | None


@dataclass(frozen=True)
class DCFCheck:
    code: str
    severity: Literal["warning", "info"]
    message: str


@dataclass(frozen=True)
class SensitivityTable:
    wacc_values: list[float]
    growth_values: list[float]
    # Rows follow wacc_values, columns follow growth_values. None where WACC <= growth.
    value_per_share: list[list[float | None]]


@dataclass(frozen=True)
class DCFResult:
    projection: list[ProjectionYear]
    wacc: WaccBreakdown
    terminal_value: TerminalValue
    bridge: EquityBridge
    sensitivity: SensitivityTable
    checks: list[DCFCheck]


@dataclass(frozen=True)
class _OperatingYear:
    year: int
    revenue: float
    revenue_growth: float
    ebit: float
    ebit_margin: float
    taxes: float
    nopat: float
    da: float
    capex: float
    change_in_nwc: float
    ufcf: float

    @property
    def ebitda(self) -> float:
        return self.ebit + self.da


def run_dcf(
    inputs: DCFInputs,
    *,
    wacc_steps: Sequence[float] = DEFAULT_WACC_STEPS,
    growth_steps: Sequence[float] = DEFAULT_GROWTH_STEPS,
) -> DCFResult:
    _validate(inputs)
    operating = project_operating_years(inputs)
    wacc = calculate_wacc(inputs)
    pv_ufcf, terminal_value, pv_terminal_value = _enterprise_value_parts(
        [row.ufcf for row in operating], wacc.wacc, inputs.terminal_growth, inputs.mid_year
    )

    projection = [_discounted_year(row, wacc.wacc, inputs.mid_year) for row in operating]
    terminal = _terminal_value_detail(inputs, operating[-1], wacc.wacc, terminal_value, pv_terminal_value)
    bridge = _equity_bridge(inputs, pv_ufcf, pv_terminal_value)
    sensitivity = _sensitivity(inputs, operating, wacc.wacc, wacc_steps, growth_steps)
    checks = _checks(inputs, operating, terminal, bridge)
    return DCFResult(
        projection=projection,
        wacc=wacc,
        terminal_value=terminal,
        bridge=bridge,
        sensitivity=sensitivity,
        checks=checks,
    )


def calculate_wacc(inputs: DCFInputs) -> WaccBreakdown:
    if inputs.market_cap <= 0:
        raise DCFInputError("Market capitalisation must be positive to weight the cost of equity.")
    if inputs.total_debt < 0:
        raise DCFInputError("Total debt cannot be negative.")

    capital = inputs.market_cap + inputs.total_debt
    cost_of_equity = inputs.risk_free_rate + inputs.beta * inputs.equity_risk_premium
    after_tax_cost_of_debt = inputs.pre_tax_cost_of_debt * (1 - inputs.tax_rate)
    equity_weight = inputs.market_cap / capital
    debt_weight = inputs.total_debt / capital
    return WaccBreakdown(
        cost_of_equity=cost_of_equity,
        after_tax_cost_of_debt=after_tax_cost_of_debt,
        equity_weight=equity_weight,
        debt_weight=debt_weight,
        wacc=equity_weight * cost_of_equity + debt_weight * after_tax_cost_of_debt,
    )


def project_operating_years(inputs: DCFInputs) -> list[_OperatingYear]:
    growth_rates = _per_year(inputs.revenue_growth, inputs.years, "revenue_growth")
    margins = _per_year(inputs.ebit_margin, inputs.years, "ebit_margin")

    rows: list[_OperatingYear] = []
    previous_revenue = inputs.base_revenue
    for index, (growth, margin) in enumerate(zip(growth_rates, margins, strict=True), start=1):
        revenue = previous_revenue * (1 + growth)
        ebit = revenue * margin
        # Unlevered taxes: tax on EBIT as if the company had no debt. Interest is handled in WACC.
        taxes = ebit * inputs.tax_rate
        nopat = ebit - taxes
        da = revenue * inputs.da_pct_revenue
        capex = revenue * inputs.capex_pct_revenue
        # Growing revenue ties up more receivables and inventory, which consumes cash.
        change_in_nwc = (revenue - previous_revenue) * inputs.nwc_pct_revenue
        rows.append(
            _OperatingYear(
                year=index,
                revenue=revenue,
                revenue_growth=growth,
                ebit=ebit,
                ebit_margin=margin,
                taxes=taxes,
                nopat=nopat,
                da=da,
                capex=capex,
                change_in_nwc=change_in_nwc,
                # D&A is a non-cash expense, so it is added back after tax.
                ufcf=nopat + da - capex - change_in_nwc,
            )
        )
        previous_revenue = revenue
    return rows


def _validate(inputs: DCFInputs) -> None:
    if inputs.years < 1:
        raise DCFInputError("Projection period must be at least one year.")
    if inputs.base_revenue <= 0:
        raise DCFInputError("Base revenue must be positive.")
    if not 0 <= inputs.tax_rate < 1:
        raise DCFInputError("Tax rate must be between 0% and 100%.")
    if inputs.shares_outstanding <= 0:
        raise DCFInputError("Shares outstanding must be positive.")
    if inputs.cash < 0:
        raise DCFInputError("Cash cannot be negative.")
    if inputs.exit_multiple is not None and inputs.exit_multiple <= 0:
        raise DCFInputError("Exit multiple must be positive when provided.")


def _per_year(value: float | Sequence[float], years: int, name: str) -> list[float]:
    if isinstance(value, int | float):
        return [float(value)] * years
    values = [float(item) for item in value]
    if len(values) != years:
        raise DCFInputError(f"{name} has {len(values)} values but the projection is {years} years.")
    return values


def _discount_period(year: int, mid_year: bool) -> float:
    return year - 0.5 if mid_year else float(year)


def _discount_factor(wacc: float, period: float) -> float:
    return 1 / (1 + wacc) ** period


def _perpetuity_value(final_ufcf: float, wacc: float, growth: float) -> float:
    if wacc <= growth:
        raise DCFInputError(
            f"WACC ({wacc:.2%}) must be greater than terminal growth ({growth:.2%}); "
            "otherwise the terminal value is infinite."
        )
    return final_ufcf * (1 + growth) / (wacc - growth)


def _enterprise_value_parts(ufcfs: list[float], wacc: float, growth: float, mid_year: bool) -> tuple[float, float, float]:
    pv_ufcf = sum(ufcf * _discount_factor(wacc, _discount_period(year, mid_year)) for year, ufcf in enumerate(ufcfs, start=1))
    terminal_value = _perpetuity_value(ufcfs[-1], wacc, growth)
    pv_terminal_value = terminal_value * _discount_factor(wacc, _discount_period(len(ufcfs), mid_year))
    return pv_ufcf, terminal_value, pv_terminal_value


def _discounted_year(row: _OperatingYear, wacc: float, mid_year: bool) -> ProjectionYear:
    period = _discount_period(row.year, mid_year)
    factor = _discount_factor(wacc, period)
    return ProjectionYear(
        year=row.year,
        revenue=row.revenue,
        revenue_growth=row.revenue_growth,
        ebit=row.ebit,
        ebit_margin=row.ebit_margin,
        taxes=row.taxes,
        nopat=row.nopat,
        da=row.da,
        ebitda=row.ebitda,
        capex=row.capex,
        change_in_nwc=row.change_in_nwc,
        ufcf=row.ufcf,
        discount_period=period,
        discount_factor=factor,
        pv_ufcf=row.ufcf * factor,
    )


def _terminal_value_detail(
    inputs: DCFInputs,
    final_year: _OperatingYear,
    wacc: float,
    terminal_value: float,
    pv_terminal_value: float,
) -> TerminalValue:
    period = _discount_period(inputs.years, inputs.mid_year)
    # An exit multiple prices the business at the end of year N. The perpetuity TV is anchored at
    # `period` (N, or N - 0.5 under mid-year timing), so roll it forward to compare like with like.
    # The factor is 1 for year-end timing and sqrt(1 + WACC) for mid-year timing.
    timing = (1 + wacc) ** (inputs.years - period)
    value_at_year_end = terminal_value * timing

    implied_exit_multiple = value_at_year_end / final_year.ebitda if final_year.ebitda > 0 else None

    exit_value: float | None = None
    implied_growth: float | None = None
    if inputs.exit_multiple is not None:
        exit_value = inputs.exit_multiple * final_year.ebitda
        # Restate the exit value on the perpetuity's timing, then solve TV = UFCF x (1 + g) / (WACC - g) for g.
        perpetuity_equivalent = exit_value / timing
        denominator = perpetuity_equivalent + final_year.ufcf
        if denominator != 0:
            implied_growth = (perpetuity_equivalent * wacc - final_year.ufcf) / denominator

    return TerminalValue(
        growth_rate=inputs.terminal_growth,
        value=terminal_value,
        discount_period=period,
        present_value=pv_terminal_value,
        implied_exit_multiple=implied_exit_multiple,
        exit_multiple=inputs.exit_multiple,
        exit_multiple_value=exit_value,
        exit_multiple_implied_growth=implied_growth,
    )


def _equity_bridge(inputs: DCFInputs, pv_ufcf: float, pv_terminal_value: float) -> EquityBridge:
    enterprise_value = pv_ufcf + pv_terminal_value
    net_debt = inputs.total_debt - inputs.cash
    equity_value = enterprise_value - net_debt
    return EquityBridge(
        pv_ufcf=pv_ufcf,
        pv_terminal_value=pv_terminal_value,
        enterprise_value=enterprise_value,
        total_debt=inputs.total_debt,
        cash=inputs.cash,
        net_debt=net_debt,
        equity_value=equity_value,
        shares_outstanding=inputs.shares_outstanding,
        value_per_share=equity_value / inputs.shares_outstanding,
        terminal_value_share=pv_terminal_value / enterprise_value if enterprise_value > 0 else None,
    )


def _sensitivity(
    inputs: DCFInputs,
    operating: list[_OperatingYear],
    base_wacc: float,
    wacc_steps: Sequence[float],
    growth_steps: Sequence[float],
) -> SensitivityTable:
    ufcfs = [row.ufcf for row in operating]
    net_debt = inputs.total_debt - inputs.cash
    # Rounding keeps grid labels clean (e.g. 0.085, not 0.08499999999999999).
    wacc_values = [round(base_wacc + step, 6) for step in wacc_steps]
    growth_values = [round(inputs.terminal_growth + step, 6) for step in growth_steps]

    grid: list[list[float | None]] = []
    for wacc in wacc_values:
        row: list[float | None] = []
        for growth in growth_values:
            if wacc <= growth:
                row.append(None)
                continue
            pv_ufcf, _, pv_terminal_value = _enterprise_value_parts(ufcfs, wacc, growth, inputs.mid_year)
            row.append((pv_ufcf + pv_terminal_value - net_debt) / inputs.shares_outstanding)
        grid.append(row)
    return SensitivityTable(wacc_values=wacc_values, growth_values=growth_values, value_per_share=grid)


def _checks(
    inputs: DCFInputs,
    operating: list[_OperatingYear],
    terminal: TerminalValue,
    bridge: EquityBridge,
) -> list[DCFCheck]:
    checks: list[DCFCheck] = []

    negative_years = [row.year for row in operating if row.ufcf < 0]
    if negative_years:
        years = ", ".join(str(year) for year in negative_years)
        checks.append(
            DCFCheck(
                "negative_ufcf",
                "warning",
                f"Free cash flow is negative in year {years}. A DCF is less reliable before a company generates cash.",
            )
        )

    if bridge.terminal_value_share is not None and bridge.terminal_value_share > TERMINAL_VALUE_SHARE_WARNING:
        checks.append(
            DCFCheck(
                "terminal_value_heavy",
                "warning",
                f"Terminal value is {bridge.terminal_value_share:.0%} of enterprise value, so the result depends "
                "mostly on terminal growth and WACC rather than the projection period.",
            )
        )

    if inputs.terminal_growth > TERMINAL_GROWTH_WARNING:
        checks.append(
            DCFCheck(
                "terminal_growth_high",
                "warning",
                f"Terminal growth of {inputs.terminal_growth:.1%} is above long-run economic growth; "
                "no company can outgrow the economy forever.",
            )
        )

    if bridge.equity_value <= 0:
        checks.append(
            DCFCheck("negative_equity", "warning", "Net debt exceeds enterprise value, leaving no value for shareholders.")
        )

    if terminal.exit_multiple is not None and terminal.implied_exit_multiple is not None:
        checks.append(
            DCFCheck(
                "exit_multiple_cross_check",
                "info",
                f"Perpetuity growth implies {terminal.implied_exit_multiple:.1f}x final-year EBITDA, "
                f"versus the {terminal.exit_multiple:.1f}x exit multiple provided.",
            )
        )

    return checks
