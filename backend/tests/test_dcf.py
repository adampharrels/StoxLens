from dataclasses import replace

import pytest

from app.services.dcf import DCFInputError, DCFInputs, calculate_wacc, project_operating_years, run_dcf


def _inputs(**overrides: object) -> DCFInputs:
    """Two-year example small enough to check by hand.

    Revenue 100 growing 10%, 20% EBIT margin, 25% tax, D&A 5%, capex 6%, NWC 10% of revenue.
    Cost of equity = 4% + 1.2 x 5% = 10%. No debt, so WACC = 10%. Net cash of 20, 10 shares.
    """
    base = DCFInputs(
        base_revenue=100.0,
        revenue_growth=0.10,
        ebit_margin=0.20,
        tax_rate=0.25,
        da_pct_revenue=0.05,
        capex_pct_revenue=0.06,
        nwc_pct_revenue=0.10,
        risk_free_rate=0.04,
        beta=1.2,
        equity_risk_premium=0.05,
        pre_tax_cost_of_debt=0.05,
        market_cap=800.0,
        total_debt=0.0,
        cash=20.0,
        shares_outstanding=10.0,
        terminal_growth=0.02,
        years=2,
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


def _codes(inputs: DCFInputs) -> set[str]:
    return {check.code for check in run_dcf(inputs).checks}


def test_wacc_weights_equity_and_after_tax_debt_at_market_value() -> None:
    wacc = calculate_wacc(_inputs(market_cap=800.0, total_debt=200.0))

    assert wacc.cost_of_equity == pytest.approx(0.10)  # 4% + 1.2 x 5%
    assert wacc.after_tax_cost_of_debt == pytest.approx(0.0375)  # 5% x (1 - 25%)
    assert wacc.equity_weight == pytest.approx(0.8)
    assert wacc.debt_weight == pytest.approx(0.2)
    assert wacc.wacc == pytest.approx(0.0875)  # 0.8 x 10% + 0.2 x 3.75%


def test_projection_matches_hand_calculation() -> None:
    year_1, year_2 = project_operating_years(_inputs())

    # Year 1: revenue 110, EBIT 22, NOPAT 22 x 0.75 = 16.5, D&A 5.5, capex 6.6, NWC change (110 - 100) x 10% = 1.0
    assert year_1.revenue == pytest.approx(110.0)
    assert year_1.nopat == pytest.approx(16.5)
    assert year_1.change_in_nwc == pytest.approx(1.0)
    assert year_1.ufcf == pytest.approx(14.4)  # 16.5 + 5.5 - 6.6 - 1.0

    # Year 2: revenue 121, EBIT 24.2, NOPAT 18.15, D&A 6.05, capex 7.26, NWC change 1.1
    assert year_2.revenue == pytest.approx(121.0)
    assert year_2.ebitda == pytest.approx(30.25)  # 24.2 + 6.05
    assert year_2.ufcf == pytest.approx(15.84)  # 18.15 + 6.05 - 7.26 - 1.1


def test_valuation_matches_hand_calculation() -> None:
    result = run_dcf(_inputs())
    bridge = result.bridge

    # PV of UFCF: 14.4 / 1.1 + 15.84 / 1.21 = 13.0909 + 13.0909
    assert bridge.pv_ufcf == pytest.approx(26.181818, rel=1e-6)
    # TV = 15.84 x 1.02 / (10% - 2%) = 201.96, discounted two years: 201.96 / 1.21
    assert result.terminal_value.value == pytest.approx(201.96)
    assert bridge.pv_terminal_value == pytest.approx(166.909091, rel=1e-6)
    assert bridge.enterprise_value == pytest.approx(193.090909, rel=1e-6)
    # Net cash of 20 is added: equity = EV - (0 debt - 20 cash)
    assert bridge.net_debt == pytest.approx(-20.0)
    assert bridge.equity_value == pytest.approx(213.090909, rel=1e-6)
    assert bridge.value_per_share == pytest.approx(21.309091, rel=1e-6)
    # Implied exit multiple: 201.96 / 30.25 final-year EBITDA
    assert result.terminal_value.implied_exit_multiple == pytest.approx(6.676364, rel=1e-6)


def test_projection_rows_carry_discounting_detail() -> None:
    result = run_dcf(_inputs())

    assert [row.discount_period for row in result.projection] == [1.0, 2.0]
    assert result.projection[1].discount_factor == pytest.approx(1 / 1.21)
    assert sum(row.pv_ufcf for row in result.projection) == pytest.approx(result.bridge.pv_ufcf)


def test_mid_year_convention_pulls_every_cash_flow_half_a_year_earlier() -> None:
    year_end = run_dcf(_inputs())
    mid_year = run_dcf(_inputs(mid_year=True))

    # Every flow, including the perpetuity, is discounted half a period less, so EV scales by (1 + WACC)^0.5.
    assert mid_year.bridge.enterprise_value == pytest.approx(year_end.bridge.enterprise_value * 1.1**0.5)
    assert [row.discount_period for row in mid_year.projection] == [0.5, 1.5]
    assert mid_year.terminal_value.discount_period == 1.5


@pytest.mark.parametrize("mid_year", [False, True])
def test_exit_multiple_cross_check_round_trips_to_terminal_growth(mid_year: bool) -> None:
    # Feeding the implied exit multiple back in must recover the terminal growth rate exactly.
    implied = run_dcf(_inputs(mid_year=mid_year)).terminal_value.implied_exit_multiple
    assert implied is not None

    result = run_dcf(_inputs(mid_year=mid_year, exit_multiple=implied))

    assert result.terminal_value.exit_multiple_implied_growth == pytest.approx(0.02)
    assert "exit_multiple_cross_check" in {check.code for check in result.checks}


def test_sensitivity_grid_centres_on_base_case_and_moves_the_right_way() -> None:
    result = run_dcf(_inputs())
    grid = result.sensitivity

    assert grid.wacc_values == [0.09, 0.095, 0.1, 0.105, 0.11]
    assert grid.growth_values == [0.015, 0.0175, 0.02, 0.0225, 0.025]
    assert grid.value_per_share[2][2] == pytest.approx(result.bridge.value_per_share)
    centre_row = [value for value in grid.value_per_share[2] if value is not None]
    centre_column = [row[2] for row in grid.value_per_share if row[2] is not None]
    assert centre_row == sorted(centre_row)  # higher growth -> higher value
    assert centre_column == sorted(centre_column, reverse=True)  # higher WACC -> lower value


def test_sensitivity_grid_blanks_cells_where_wacc_does_not_exceed_growth() -> None:
    result = run_dcf(_inputs(), wacc_steps=(-0.08, 0.0), growth_steps=(0.0, 0.01))

    # WACC 2% against growth 2% and 3% has no finite terminal value.
    assert result.sensitivity.value_per_share[0] == [None, None]
    assert all(value is not None for value in result.sensitivity.value_per_share[1])


def test_terminal_growth_at_or_above_wacc_is_rejected() -> None:
    with pytest.raises(DCFInputError, match="must be greater than terminal growth"):
        run_dcf(_inputs(terminal_growth=0.10))


def test_per_year_assumptions_accept_a_list_matching_the_projection() -> None:
    year_1, year_2 = project_operating_years(_inputs(revenue_growth=[0.10, 0.05], ebit_margin=[0.20, 0.25]))

    assert year_2.revenue == pytest.approx(115.5)  # 110 x 1.05
    assert year_2.ebit == pytest.approx(28.875)  # 115.5 x 25%

    with pytest.raises(DCFInputError, match="revenue_growth has 3 values"):
        project_operating_years(_inputs(revenue_growth=[0.1, 0.1, 0.1]))


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"shares_outstanding": 0.0}, "Shares outstanding"),
        ({"tax_rate": 1.0}, "Tax rate"),
        ({"base_revenue": 0.0}, "Base revenue"),
        ({"market_cap": 0.0}, "Market capitalisation"),
        ({"years": 0}, "at least one year"),
        ({"exit_multiple": -5.0}, "Exit multiple"),
    ],
)
def test_invalid_inputs_are_rejected(overrides: dict[str, object], message: str) -> None:
    with pytest.raises(DCFInputError, match=message):
        run_dcf(_inputs(**overrides))


def test_base_case_flags_terminal_value_heavy_valuation() -> None:
    # PV of TV is 166.9 of 193.1 EV, about 86%.
    assert "terminal_value_heavy" in _codes(_inputs())


def test_checks_flag_negative_cash_flow_high_growth_and_negative_equity() -> None:
    assert "negative_ufcf" in _codes(_inputs(capex_pct_revenue=0.30))
    assert "terminal_growth_high" in _codes(_inputs(terminal_growth=0.05))
    assert "negative_equity" in _codes(_inputs(total_debt=500.0, cash=0.0))
    assert _codes(_inputs(terminal_growth=0.0, revenue_growth=0.0, years=10)) == set()
