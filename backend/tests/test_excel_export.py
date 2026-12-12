import json
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from pycel import ExcelCompiler

from app.main import app
from app.services import fundamentals
from app.services.excel_export import (
    FIRST_YEAR_COLUMN,
    ROW,
    SENSITIVITY_FIRST_COLUMN,
    SENSITIVITY_HEADER_ROW,
    VALUE_PER_SHARE_CELL,
    build_dcf_workbook,
)
from app.services.fundamentals import CompanyFinancials, parse_company_financials
from app.services.valuation import Valuation, value_company

FIXTURE = Path(__file__).parent / "fixtures" / "alphavantage_ibm.json"
EXPORTED_AT = datetime(2026, 11, 18, 9, 30, tzinfo=UTC)
HAND_EXAMPLE = {
    "base_revenue": 100e6,
    "revenue_growth": 0.10,
    "ebit_margin": 0.20,
    "tax_rate": 0.25,
    "da_pct_revenue": 0.05,
    "capex_pct_revenue": 0.06,
    "nwc_pct_revenue": 0.10,
    "beta": 1.2,
    "pre_tax_cost_of_debt": 0.05,
    "market_cap": 800e6,
    "total_debt": 0.0,
    "cash": 20e6,
    "shares_outstanding": 10e6,
    "risk_free_rate": 0.04,
    "terminal_growth": 0.02,
    "years": 2,
}


@pytest.fixture(autouse=True)
def _no_env_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("DCF_RISK_FREE_RATE", "DCF_EQUITY_RISK_PREMIUM", "DCF_TERMINAL_GROWTH"):
        monkeypatch.delenv(name, raising=False)


def _ibm() -> CompanyFinancials:
    return parse_company_financials("IBM", "IBM", json.loads(FIXTURE.read_text()))


def _export(tmp_path: Path, financials: CompanyFinancials | None, overrides: dict) -> tuple[Valuation, ExcelCompiler]:
    valuation = value_company(financials, overrides)
    content = build_dcf_workbook(
        ticker="IBM",
        currency="USD",
        assumptions=valuation.assumptions,
        result=valuation.result,
        financials=financials,
        generated_at=EXPORTED_AT,
    )
    path = tmp_path / "model.xlsx"
    path.write_bytes(content)
    return valuation, ExcelCompiler(filename=str(path))


def _dcf(column_offset: int, row_key: str) -> str:
    return f"DCF!{get_column_letter(FIRST_YEAR_COLUMN + column_offset)}{ROW[row_key]}"


@pytest.mark.parametrize(
    "overrides",
    [{}, {"mid_year": True}, {"terminal_growth": 0.02, "exit_multiple": 12.0}, {"years": 7}],
    ids=["base", "mid-year", "exit-multiple", "seven-years"],
)
def test_excel_recalculates_to_the_engine_value_per_share(tmp_path: Path, overrides: dict) -> None:
    valuation, excel = _export(tmp_path, _ibm(), overrides)
    bridge = valuation.result.bridge

    assert excel.evaluate(VALUE_PER_SHARE_CELL) == pytest.approx(bridge.value_per_share, abs=0.005)
    assert excel.evaluate(f"DCF!C{ROW['enterprise_value']}") == pytest.approx(bridge.enterprise_value / 1e6)
    assert excel.evaluate(f"DCF!C{ROW['wacc']}") == pytest.approx(valuation.result.wacc.wacc)
    assert excel.evaluate("Cover!C19") == "OK"  # the workbook's own check row


def test_projection_cells_match_the_engine_year_by_year(tmp_path: Path) -> None:
    valuation, excel = _export(tmp_path, _ibm(), {"mid_year": True})

    for offset, year in enumerate(valuation.result.projection):
        assert excel.evaluate(_dcf(offset, "revenue")) == pytest.approx(year.revenue / 1e6)
        assert excel.evaluate(_dcf(offset, "ufcf")) == pytest.approx(year.ufcf / 1e6)
        assert excel.evaluate(_dcf(offset, "nwc")) == pytest.approx(-year.change_in_nwc / 1e6)
        assert excel.evaluate(_dcf(offset, "period")) == year.discount_period
        assert excel.evaluate(_dcf(offset, "pv_ufcf")) == pytest.approx(year.pv_ufcf / 1e6)


def test_hand_calculated_example_reproduces_in_excel(tmp_path: Path) -> None:
    _, excel = _export(tmp_path, None, HAND_EXAMPLE)

    # Same figures as test_dcf.py: UFCF 14.4 and 15.84, TV 201.96, EV 193.09, value per share 21.31
    assert excel.evaluate(_dcf(0, "ufcf")) == pytest.approx(14.4)
    assert excel.evaluate(_dcf(1, "ufcf")) == pytest.approx(15.84)
    assert excel.evaluate(f"DCF!C{ROW['terminal_value']}") == pytest.approx(201.96)
    assert excel.evaluate(f"DCF!C{ROW['enterprise_value']}") == pytest.approx(193.090909, rel=1e-6)
    assert excel.evaluate(VALUE_PER_SHARE_CELL) == pytest.approx(21.309091, rel=1e-6)
    assert excel.evaluate(f"DCF!C{ROW['implied_multiple']}") == pytest.approx(6.676364, rel=1e-6)
    assert excel.evaluate(f"DCF!C{ROW['exit_implied_growth']}") == "n/a"  # no exit multiple given


def test_exit_multiple_cross_check_matches_the_engine(tmp_path: Path) -> None:
    valuation, excel = _export(tmp_path, _ibm(), {"exit_multiple": 12.0, "mid_year": True})

    implied = valuation.result.terminal_value.exit_multiple_implied_growth
    assert excel.evaluate(f"DCF!C{ROW['exit_implied_growth']}") == pytest.approx(implied)
    assert excel.evaluate(f"DCF!C{ROW['implied_multiple']}") == pytest.approx(valuation.result.terminal_value.implied_exit_multiple)


def test_sensitivity_grid_matches_the_engine_cell_by_cell(tmp_path: Path) -> None:
    # Growth of 9% puts the low-WACC rows at or below growth, so the grid includes n/a cells.
    valuation, excel = _export(tmp_path, None, {**HAND_EXAMPLE, "terminal_growth": 0.09})
    grid = valuation.result.sensitivity

    for j, growth in enumerate(grid.growth_values):
        header = f"Sensitivity!{get_column_letter(SENSITIVITY_FIRST_COLUMN + j)}{SENSITIVITY_HEADER_ROW}"
        assert excel.evaluate(header) == pytest.approx(growth)
    for i, wacc in enumerate(grid.wacc_values):
        row = SENSITIVITY_HEADER_ROW + 1 + i
        assert excel.evaluate(f"Sensitivity!B{row}") == pytest.approx(wacc)
        for j, expected in enumerate(grid.value_per_share[i]):
            value = excel.evaluate(f"Sensitivity!{get_column_letter(SENSITIVITY_FIRST_COLUMN + j)}{row}")
            if expected is None:
                assert value == "n/a"
            else:
                assert value == pytest.approx(expected, abs=0.005)
    assert any(cell is None for row in grid.value_per_share for cell in row)


def test_changing_an_input_in_excel_recalculates_the_model(tmp_path: Path) -> None:
    _, excel = _export(tmp_path, _ibm(), {})
    terminal_growth_cell = load_workbook(tmp_path / "model.xlsx")["DCF"][f"C{ROW['terminal_growth']}"].value.lstrip("=")

    excel.evaluate(VALUE_PER_SHARE_CELL)  # pycel tracks dependencies only after a first evaluation
    excel.set_value(terminal_growth_cell, 0.02)
    expected = value_company(_ibm(), {"terminal_growth": 0.02}).result.bridge.value_per_share

    assert excel.evaluate(VALUE_PER_SHARE_CELL) == pytest.approx(expected, abs=0.005)


def test_workbook_follows_model_colour_conventions(tmp_path: Path) -> None:
    _export(tmp_path, _ibm(), {})
    workbook = load_workbook(tmp_path / "model.xlsx")
    dcf, assumptions = workbook["DCF"], workbook["Assumptions"]

    assert workbook.sheetnames == ["Cover", "Assumptions", "DCF", "Sensitivity", "Historicals"]
    assert workbook.calculation.fullCalcOnLoad is True  # formulas have no cached values
    assert assumptions["C5"].font.color.rgb == "FF0000FF"  # hard-coded input: blue
    assert dcf[f"D{ROW['revenue']}"].font.color.rgb == "FF000000"  # same-sheet formula: black
    assert dcf[f"D{ROW['growth']}"].font.color.rgb == "FF007A33"  # link to another sheet: green
    assert dcf[f"C{ROW['value_per_share']}"].value == f"=C{ROW['equity_value']}/C{ROW['shares']}"
    assert workbook["Historicals"]["C4"].value == "FY2022"


def test_export_endpoint_returns_a_named_xlsx_download() -> None:
    client = TestClient(app)
    fundamentals._memory_financials.clear()
    fundamentals.save_company_financials(None, _ibm())
    try:
        response = client.post("/api/valuation/IBM/export", json={"overrides": {"terminal_growth": 0.02}})
        missing = client.post("/api/valuation/BHP.AX/export", json={"overrides": {}})
    finally:
        fundamentals._memory_financials.clear()

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert response.headers["content-disposition"].startswith('attachment; filename="IBM_DCF_')
    workbook = load_workbook(BytesIO(response.content))
    assert workbook["Assumptions"]["C18"].value == pytest.approx(0.02)  # terminal growth override
    assert missing.status_code == 422
    assert missing.json()["detail"].startswith("Provide values for")
