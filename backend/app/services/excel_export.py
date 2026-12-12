"""Export a valuation as an Excel model with live formulas.

The workbook mirrors the DCF engine cell by cell, so a reader can audit every step in Excel and change any
input to see the model recalculate. Conventions follow sell-side models:

- Blue font: hard-coded inputs. Black: formulas on the same sheet. Green: links to another sheet.
- Money in millions, negatives in brackets, deductions shown as negative numbers.
- The Cover sheet checks Excel's value per share against the StoxLens engine; it should read 0.00.

Absolute cell references are used instead of defined names so any spreadsheet tool can evaluate the file.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from app.services.dcf import DEFAULT_GROWTH_STEPS, DEFAULT_WACC_STEPS, DCFResult
from app.services.fundamentals import CompanyFinancials
from app.services.valuation import Assumption, historical_years

INPUT = Font(color="FF0000FF")
LINK = Font(color="FF007A33")
FORMULA = Font(color="FF000000")
BOLD = Font(bold=True)
TITLE = Font(bold=True, size=14)
SECTION = Font(bold=True, color="FF5C5A55")
HEADER_FILL = PatternFill("solid", fgColor="FFF0EEE9")
TOTAL_BORDER = Border(top=Side(style="thin"))

MILLIONS = '#,##0;(#,##0);"–"'
MILLIONS_1DP = '#,##0.0;(#,##0.0);"–"'
PERCENT = '0.0%;(0.0%);"–"'
PERCENT_2DP = "0.00%"
PER_SHARE = "#,##0.00;(#,##0.00)"
MULTIPLE = '0.0"x"'
FACTOR = "0.000"
YEAR = '"Year "0'

# Fixed rows on the DCF sheet. Projection columns start at D (year 1); column C holds the base year.
FIRST_YEAR_COLUMN = 4
ROW = {
    "year": 4,
    "revenue": 5,
    "growth": 6,
    "ebit": 7,
    "margin": 8,
    "taxes": 9,
    "nopat": 10,
    "da": 11,
    "capex": 12,
    "nwc": 13,
    "ufcf": 14,
    "ebitda": 16,
    "period": 17,
    "factor": 18,
    "pv_ufcf": 19,
    "cost_of_equity": 23,
    "after_tax_debt": 24,
    "equity_weight": 25,
    "debt_weight": 26,
    "wacc": 27,
    "terminal_growth": 31,
    "terminal_value": 32,
    "tv_period": 33,
    "pv_tv": 34,
    "implied_multiple": 35,
    "exit_multiple": 36,
    "exit_implied_growth": 37,
    "sum_pv_ufcf": 41,
    "bridge_pv_tv": 42,
    "enterprise_value": 43,
    "less_debt": 44,
    "plus_cash": 45,
    "equity_value": 46,
    "shares": 47,
    "value_per_share": 48,
    "tv_share": 49,
}
VALUE_PER_SHARE_CELL = f"DCF!C{ROW['value_per_share']}"
SENSITIVITY_HEADER_ROW = 4
SENSITIVITY_FIRST_COLUMN = 3

MONEY_KEYS = {"base_revenue", "market_cap", "total_debt", "cash", "shares_outstanding"}
PERCENT_KEYS = {
    "tax_rate",
    "da_pct_revenue",
    "capex_pct_revenue",
    "nwc_pct_revenue",
    "risk_free_rate",
    "equity_risk_premium",
    "pre_tax_cost_of_debt",
    "terminal_growth",
}
SCALAR_ORDER = [
    "base_revenue",
    "tax_rate",
    "da_pct_revenue",
    "capex_pct_revenue",
    "nwc_pct_revenue",
    "risk_free_rate",
    "beta",
    "equity_risk_premium",
    "pre_tax_cost_of_debt",
    "market_cap",
    "total_debt",
    "cash",
    "shares_outstanding",
    "terminal_growth",
    "exit_multiple",
    "mid_year",
]


@dataclass(frozen=True)
class _Refs:
    scalar: dict[str, str]
    growth: list[str]
    margin: list[str]


def build_dcf_workbook(
    *,
    ticker: str,
    currency: str,
    assumptions: Mapping[str, Assumption],
    result: DCFResult,
    financials: CompanyFinancials | None,
    generated_at: datetime,
) -> bytes:
    years = len(result.projection)
    workbook = Workbook()
    cover = workbook.active
    assert cover is not None
    cover.title = "Cover"
    refs = _assumptions_sheet(workbook.create_sheet("Assumptions"), ticker, currency, assumptions, years)
    _dcf_sheet(workbook.create_sheet("DCF"), ticker, currency, refs, years)
    _sensitivity_sheet(workbook.create_sheet("Sensitivity"), currency, result, years)
    _historicals_sheet(workbook.create_sheet("Historicals"), currency, financials)
    _cover_sheet(cover, ticker, currency, result, financials, generated_at)
    # openpyxl saves formulas without cached results, so ask Excel to calculate everything on open.
    workbook.calculation.fullCalcOnLoad = True

    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _assumptions_sheet(
    sheet: Worksheet, ticker: str, currency: str, assumptions: Mapping[str, Assumption], years: int
) -> _Refs:
    _title(sheet, f"{ticker} – Assumptions", f"{currency or 'Currency'} millions unless stated. Blue cells are inputs.")
    _headers(sheet, 4, ["Assumption", "Value", "Unit", "Source", "How it was derived"], start_column=2)

    scalar: dict[str, str] = {}
    row = 5
    for key in SCALAR_ORDER:
        assumption = assumptions[key]
        value = _scalar(key, assumption.value)
        sheet.cell(row, 2, assumption.label)
        cell = sheet.cell(row, 3)
        if key in MONEY_KEYS and isinstance(value, int | float):
            cell.value = float(value) / 1e6
            cell.number_format = MILLIONS_1DP
            unit = "M" if key != "shares_outstanding" else "M shares"
        elif key in PERCENT_KEYS:
            cell.value = value
            cell.number_format = PERCENT_2DP
            unit = "%"
        elif key == "exit_multiple":
            cell.value = value  # Left blank when not provided; formulas treat blank as "no cross-check".
            cell.number_format = MULTIPLE
            unit = "x EBITDA"
        elif key == "mid_year":
            cell.value = bool(value)
            unit = "TRUE / FALSE"
        else:
            cell.value = value
            cell.number_format = "0.00"
            unit = ""
        cell.font = INPUT
        sheet.cell(row, 4, unit)
        sheet.cell(row, 5, assumption.source)
        sheet.cell(row, 6, assumption.note).alignment = Alignment(wrap_text=True, vertical="top")
        scalar[key] = f"Assumptions!$C${row}"
        row += 1

    row += 1
    sheet.cell(row, 2, "Per-year drivers").font = SECTION
    row += 1
    sheet.cell(row, 2, "Projection year")
    for index in range(years):
        header = sheet.cell(row, 3 + index, index + 1)
        header.number_format = YEAR
        header.font = BOLD
        header.fill = HEADER_FILL
    growth_row, margin_row = row + 1, row + 2
    growth = _per_year_values(assumptions["revenue_growth"].value, years)
    margin = _per_year_values(assumptions["ebit_margin"].value, years)
    for label, values, target_row, key in (
        ("Revenue growth", growth, growth_row, "revenue_growth"),
        ("EBIT margin", margin, margin_row, "ebit_margin"),
    ):
        sheet.cell(target_row, 2, label)
        for index, value in enumerate(values):
            cell = sheet.cell(target_row, 3 + index, value)
            cell.font = INPUT
            cell.number_format = PERCENT_2DP
        sheet.cell(target_row, 3 + years, assumptions[key].source)
    note_row = margin_row + 1
    sheet.cell(note_row, 2, assumptions["revenue_growth"].note).alignment = Alignment(wrap_text=False)
    sheet.cell(
        note_row + 1, 2, f"Projection length ({years} years) sets the model's columns; change it in StoxLens and re-export."
    )

    _widths(sheet, {"A": 2, "B": 34, "C": 14, "D": 12, "E": 12, "F": 90})
    for index in range(years + 1):
        letter = get_column_letter(3 + index)
        sheet.column_dimensions[letter].width = max(sheet.column_dimensions[letter].width or 0, 12)
    sheet.freeze_panes = "C5"
    return _Refs(
        scalar=scalar,
        growth=[f"Assumptions!${get_column_letter(3 + index)}${growth_row}" for index in range(years)],
        margin=[f"Assumptions!${get_column_letter(3 + index)}${margin_row}" for index in range(years)],
    )


def _dcf_sheet(sheet: Worksheet, ticker: str, currency: str, refs: _Refs, years: int) -> None:
    a = refs.scalar
    r = ROW
    last = get_column_letter(FIRST_YEAR_COLUMN + years - 1)
    wacc = f"$C${r['wacc']}"
    _title(sheet, f"{ticker} – Discounted cash flow", f"{currency or 'Currency'} millions unless stated")

    _headers(sheet, r["year"], ["Unlevered free cash flow", "Base year"], start_column=2)
    for index in range(years):
        header = sheet.cell(r["year"], FIRST_YEAR_COLUMN + index, index + 1)
        header.number_format = YEAR
        header.font = BOLD
        header.fill = HEADER_FILL
        header.alignment = Alignment(horizontal="right")

    labels = {
        "revenue": "Revenue",
        "growth": "  Growth",
        "ebit": "EBIT",
        "margin": "  EBIT margin",
        "taxes": "Less: taxes on EBIT",
        "nopat": "NOPAT",
        "da": "Plus: D&A",
        "capex": "Less: capex",
        "nwc": "Less: increase in net working capital",
        "ufcf": "Unlevered free cash flow",
        "ebitda": "Memo: EBITDA",
        "period": "Discount period (years)",
        "factor": "Discount factor",
        "pv_ufcf": "PV of free cash flow",
    }
    for key, label in labels.items():
        sheet.cell(r[key], 2, label)
    for key in ("revenue", "ufcf", "pv_ufcf"):
        sheet.cell(r[key], 2).font = BOLD

    _link(sheet, f"C{r['revenue']}", f"={a['base_revenue']}", MILLIONS)
    for index in range(years):
        col = get_column_letter(FIRST_YEAR_COLUMN + index)
        prev = get_column_letter(FIRST_YEAR_COLUMN + index - 1)
        _formula(sheet, f"{col}{r['revenue']}", f"={prev}{r['revenue']}*(1+{col}{r['growth']})", MILLIONS, bold=True)
        _link(sheet, f"{col}{r['growth']}", f"={refs.growth[index]}", PERCENT)
        _formula(sheet, f"{col}{r['ebit']}", f"={col}{r['revenue']}*{col}{r['margin']}", MILLIONS)
        _link(sheet, f"{col}{r['margin']}", f"={refs.margin[index]}", PERCENT)
        # Unlevered tax: tax on EBIT as if the company had no debt; the interest tax shield sits in WACC.
        _formula(sheet, f"{col}{r['taxes']}", f"=-{col}{r['ebit']}*{a['tax_rate']}", MILLIONS)
        _formula(sheet, f"{col}{r['nopat']}", f"={col}{r['ebit']}+{col}{r['taxes']}", MILLIONS)
        _formula(sheet, f"{col}{r['da']}", f"={col}{r['revenue']}*{a['da_pct_revenue']}", MILLIONS)
        _formula(sheet, f"{col}{r['capex']}", f"=-{col}{r['revenue']}*{a['capex_pct_revenue']}", MILLIONS)
        _formula(
            sheet,
            f"{col}{r['nwc']}",
            f"=-({col}{r['revenue']}-{prev}{r['revenue']})*{a['nwc_pct_revenue']}",
            MILLIONS,
        )
        _formula(
            sheet,
            f"{col}{r['ufcf']}",
            f"={col}{r['nopat']}+{col}{r['da']}+{col}{r['capex']}+{col}{r['nwc']}",
            MILLIONS,
            bold=True,
            total=True,
        )
        _formula(sheet, f"{col}{r['ebitda']}", f"={col}{r['ebit']}+{col}{r['da']}", MILLIONS)
        _formula(
            sheet,
            f"{col}{r['period']}",
            f"=IF({a['mid_year']},{col}${r['year']}-0.5,{col}${r['year']})",
            "0.0",
        )
        _formula(sheet, f"{col}{r['factor']}", f"=1/(1+{wacc})^{col}{r['period']}", FACTOR)
        _formula(sheet, f"{col}{r['pv_ufcf']}", f"={col}{r['ufcf']}*{col}{r['factor']}", MILLIONS, bold=True)

    sheet.cell(r["cost_of_equity"] - 1, 2, "Discount rate (WACC)").font = SECTION
    wacc_rows = [
        ("cost_of_equity", "Cost of equity (risk-free + beta × ERP)", f"={a['risk_free_rate']}+{a['beta']}*{a['equity_risk_premium']}"),
        ("after_tax_debt", "After-tax cost of debt", f"={a['pre_tax_cost_of_debt']}*(1-{a['tax_rate']})"),
        ("equity_weight", "Equity weight (market value)", f"={a['market_cap']}/({a['market_cap']}+{a['total_debt']})"),
        ("debt_weight", "Debt weight", f"={a['total_debt']}/({a['market_cap']}+{a['total_debt']})"),
    ]
    for key, label, formula in wacc_rows:
        sheet.cell(r[key], 2, label)
        _link(sheet, f"C{r[key]}", formula, PERCENT_2DP)
    sheet.cell(r["wacc"], 2, "WACC").font = BOLD
    _formula(
        sheet,
        f"C{r['wacc']}",
        f"=C{r['equity_weight']}*C{r['cost_of_equity']}+C{r['debt_weight']}*C{r['after_tax_debt']}",
        PERCENT_2DP,
        bold=True,
        total=True,
    )

    sheet.cell(r["terminal_growth"] - 1, 2, "Terminal value (perpetuity growth)").font = SECTION
    sheet.cell(r["terminal_growth"], 2, "Terminal growth")
    _link(sheet, f"C{r['terminal_growth']}", f"={a['terminal_growth']}", PERCENT_2DP)
    g = f"$C${r['terminal_growth']}"
    sheet.cell(r["terminal_value"], 2, f"Terminal value = UFCF year {years} × (1 + g) / (WACC − g)")
    _formula(
        sheet,
        f"C{r['terminal_value']}",
        f'=IF({wacc}<={g},"WACC must exceed g",{last}{r["ufcf"]}*(1+{g})/({wacc}-{g}))',
        MILLIONS,
    )
    sheet.cell(r["tv_period"], 2, "Terminal value discount period")
    _formula(sheet, f"C{r['tv_period']}", f"=IF({a['mid_year']},{years}-0.5,{years})", "0.0")
    sheet.cell(r["pv_tv"], 2, "PV of terminal value")
    _formula(sheet, f"C{r['pv_tv']}", f"=C{r['terminal_value']}/(1+{wacc})^C{r['tv_period']}", MILLIONS)
    # Restate the perpetuity at the end of year N (it is anchored half a year earlier under mid-year timing).
    timing = f"(1+{wacc})^({years}-C{r['tv_period']})"
    sheet.cell(r["implied_multiple"], 2, f"Implied EV/EBITDA exit multiple (year {years})")
    _formula(
        sheet,
        f"C{r['implied_multiple']}",
        f'=IF({last}{r["ebitda"]}>0,C{r["terminal_value"]}*{timing}/{last}{r["ebitda"]},"n/a")',
        MULTIPLE,
    )
    sheet.cell(r["exit_multiple"], 2, "Exit multiple cross-check (input)")
    _link(sheet, f"C{r['exit_multiple']}", f'=IF({a["exit_multiple"]}>0,{a["exit_multiple"]},"none")', MULTIPLE)
    sheet.cell(r["exit_implied_growth"], 2, "Growth implied by exit multiple")
    exit_value = f"{a['exit_multiple']}*{last}{r['ebitda']}/{timing}"
    _formula(
        sheet,
        f"C{r['exit_implied_growth']}",
        f'=IF({a["exit_multiple"]}>0,({exit_value}*{wacc}-{last}{r["ufcf"]})/({exit_value}+{last}{r["ufcf"]}),"n/a")',
        PERCENT_2DP,
    )

    first = get_column_letter(FIRST_YEAR_COLUMN)
    sheet.cell(r["sum_pv_ufcf"] - 1, 2, "Enterprise value to equity value").font = SECTION
    bridge = [
        ("sum_pv_ufcf", f"PV of free cash flow (years 1–{years})", f"=SUM({first}{r['pv_ufcf']}:{last}{r['pv_ufcf']})", False),
        ("bridge_pv_tv", "PV of terminal value", f"=C{r['pv_tv']}", False),
        ("enterprise_value", "Enterprise value", f"=C{r['sum_pv_ufcf']}+C{r['bridge_pv_tv']}", True),
        ("equity_value", "Equity value", f"=C{r['enterprise_value']}+C{r['less_debt']}+C{r['plus_cash']}", True),
    ]
    for key, label, formula, is_total in bridge:
        sheet.cell(r[key], 2, label).font = BOLD if is_total else FORMULA
        _formula(sheet, f"C{r[key]}", formula, MILLIONS, bold=is_total, total=is_total)
    sheet.cell(r["less_debt"], 2, "Less: total debt")
    _link(sheet, f"C{r['less_debt']}", f"=-{a['total_debt']}", MILLIONS)
    sheet.cell(r["plus_cash"], 2, "Plus: cash and short-term investments")
    _link(sheet, f"C{r['plus_cash']}", f"={a['cash']}", MILLIONS)
    sheet.cell(r["shares"], 2, "Shares outstanding (M)")
    _link(sheet, f"C{r['shares']}", f"={a['shares_outstanding']}", MILLIONS_1DP)
    sheet.cell(r["value_per_share"], 2, f"Value per share ({currency})" if currency else "Value per share").font = BOLD
    _formula(sheet, f"C{r['value_per_share']}", f"=C{r['equity_value']}/C{r['shares']}", PER_SHARE, bold=True, total=True)
    sheet.cell(r["tv_share"], 2, "Terminal value as % of enterprise value")
    _formula(sheet, f"C{r['tv_share']}", f"=C{r['bridge_pv_tv']}/C{r['enterprise_value']}", PERCENT)

    _widths(sheet, {"A": 2, "B": 48, "C": 14})
    for index in range(years):
        sheet.column_dimensions[get_column_letter(FIRST_YEAR_COLUMN + index)].width = 13
    sheet.freeze_panes = f"{first}{r['year'] + 1}"


def _sensitivity_sheet(sheet: Worksheet, currency: str, result: DCFResult, years: int) -> None:
    r = ROW
    # Same steps as the engine's grid (valuations always run with the defaults).
    wacc_steps, growth_steps = list(DEFAULT_WACC_STEPS), list(DEFAULT_GROWTH_STEPS)
    _title(sheet, "Value per share sensitivity", "Rows: WACC. Columns: terminal growth. Every cell recalculates from the DCF sheet.")

    header_row, first_col = SENSITIVITY_HEADER_ROW, SENSITIVITY_FIRST_COLUMN
    corner = sheet.cell(header_row, 2, "WACC ↓  /  growth →")
    corner.font = BOLD
    corner.fill = HEADER_FILL
    for j, step in enumerate(growth_steps):
        # Rounded like the StoxLens engine so grid labels and values match the app exactly.
        cell = sheet.cell(header_row, first_col + j, f"=ROUND(DCF!$C${r['terminal_growth']}+({step}),6)")
        cell.number_format = PERCENT_2DP
        cell.font = BOLD
        cell.fill = HEADER_FILL

    ufcf_terms = "+".join(
        f"DCF!{get_column_letter(FIRST_YEAR_COLUMN + index)}${r['ufcf']}"
        f"/(1+$B{{row}})^DCF!{get_column_letter(FIRST_YEAR_COLUMN + index)}${r['period']}"
        for index in range(years)
    )
    last = get_column_letter(FIRST_YEAR_COLUMN + years - 1)
    for i, step in enumerate(wacc_steps):
        row = header_row + 1 + i
        label = sheet.cell(row, 2, f"=ROUND(DCF!$C${r['wacc']}+({step}),6)")
        label.number_format = PERCENT_2DP
        label.font = BOLD
        label.fill = HEADER_FILL
        for j in range(len(growth_steps)):
            g = f"{get_column_letter(first_col + j)}${header_row}"
            terminal = f"DCF!${last}${r['ufcf']}*(1+{g})/($B{row}-{g})/(1+$B{row})^DCF!$C${r['tv_period']}"
            equity = f"({ufcf_terms.format(row=row)}+{terminal}+DCF!$C${r['less_debt']}+DCF!$C${r['plus_cash']})"
            cell = sheet.cell(row, first_col + j, f'=IF($B{row}<={g},"n/a",{equity}/DCF!$C${r["shares"]})')
            cell.number_format = PER_SHARE
            if wacc_steps[i] == 0 and growth_steps[j] == 0:
                cell.font = BOLD
                cell.border = Border(*(Side(style="medium"),) * 4)

    note_row = header_row + len(wacc_steps) + 2
    sheet.cell(note_row, 2, f"Value per share in {currency or 'reporting currency'}. The outlined cell is the base case.")
    _widths(sheet, {"A": 2, "B": 22})
    for j in range(len(growth_steps)):
        sheet.column_dimensions[get_column_letter(first_col + j)].width = 12


def _historicals_sheet(sheet: Worksheet, currency: str, financials: CompanyFinancials | None) -> None:
    _title(sheet, "Historical ratios", f"{currency or 'Currency'} millions. Source figures behind the default assumptions.")
    history = list(reversed(historical_years(financials)))
    if not history:
        sheet.cell(4, 2, "No financial statements were loaded; all assumptions were entered manually.")
        _widths(sheet, {"A": 2, "B": 70})
        return

    sheet.cell(4, 2, "Fiscal year").font = BOLD
    for index, year in enumerate(history):
        cell = sheet.cell(4, 3 + index, f"FY{year.fiscal_year_end[:4]}")
        cell.font = BOLD
        cell.fill = HEADER_FILL
        cell.alignment = Alignment(horizontal="right")
    rows = [
        ("Revenue", lambda y: y.revenue / 1e6, MILLIONS),
        ("Revenue growth", lambda y: y.revenue_growth, PERCENT),
        ("Operating margin", lambda y: y.operating_margin, PERCENT),
        ("Effective tax rate", lambda y: y.effective_tax_rate, PERCENT),
        ("D&A / revenue", lambda y: y.da_pct_revenue, PERCENT),
        ("Capex / revenue", lambda y: y.capex_pct_revenue, PERCENT),
        ("Net working capital / revenue", lambda y: y.nwc_pct_revenue, PERCENT),
    ]
    for offset, (label, value, number_format) in enumerate(rows):
        row = 5 + offset
        sheet.cell(row, 2, label)
        for index, year in enumerate(history):
            cell = sheet.cell(row, 3 + index, value(year))
            cell.font = INPUT
            cell.number_format = number_format
    source = financials.source if financials else "provider"
    sheet.cell(13, 2, f"Source: {source} annual reports. Effective tax rates outside 0–50% are excluded from the default.")
    _widths(sheet, {"A": 2, "B": 32})
    for index in range(len(history)):
        sheet.column_dimensions[get_column_letter(3 + index)].width = 12


def _cover_sheet(
    sheet: Worksheet,
    ticker: str,
    currency: str,
    result: DCFResult,
    financials: CompanyFinancials | None,
    generated_at: datetime,
) -> None:
    r = ROW
    _title(sheet, f"{ticker} – DCF valuation", "Exported from StoxLens. A model output, not an investment recommendation.")
    details = [
        ("Currency", currency or "Not reported"),
        ("Units", "Millions unless stated"),
        ("Statements", f"{financials.source}, loaded {financials.fetched_at:%d %b %Y}" if financials else "Entered manually"),
        ("Exported", f"{generated_at:%d %b %Y %H:%M} UTC"),
    ]
    for offset, (label, value) in enumerate(details):
        sheet.cell(4 + offset, 2, label)
        sheet.cell(4 + offset, 3, value)

    sheet.cell(9, 2, "Key outputs").font = SECTION
    outputs = [
        ("Enterprise value", f"=DCF!C{r['enterprise_value']}", MILLIONS),
        ("Equity value", f"=DCF!C{r['equity_value']}", MILLIONS),
        ("Value per share", f"=DCF!C{r['value_per_share']}", PER_SHARE),
        ("WACC", f"=DCF!C{r['wacc']}", PERCENT_2DP),
        ("Terminal growth", f"=DCF!C{r['terminal_growth']}", PERCENT_2DP),
        ("Terminal value as % of EV", f"=DCF!C{r['tv_share']}", PERCENT),
    ]
    for offset, (label, formula, number_format) in enumerate(outputs):
        sheet.cell(10 + offset, 2, label)
        _link(sheet, f"C{10 + offset}", formula, number_format)

    sheet.cell(17, 2, "Model check").font = SECTION
    sheet.cell(18, 2, "Value per share from the StoxLens engine")
    engine = sheet.cell(18, 3, result.bridge.value_per_share)
    engine.font = INPUT
    engine.number_format = PER_SHARE
    sheet.cell(19, 2, "Excel matches StoxLens (to the cent)").font = BOLD
    # Text rather than a 0.00 difference: an uncalculated cell would show a reassuring zero in file previews.
    _formula(sheet, "C19", f'=IF(ABS(DCF!C{r["value_per_share"]}-C18)<0.005,"OK","Check")', "General", bold=True)
    sheet.cell(20, 2, "Values calculate when opened in Excel, Numbers or Google Sheets; file previews may show zeros.").font = Font(
        italic=True, color="FF8C8A84"
    )

    row = 22
    if result.checks:
        sheet.cell(row, 2, "Model warnings").font = SECTION
        for check in result.checks:
            row += 1
            sheet.cell(row, 2, f"{check.severity.title()}: {check.message}")
        row += 1

    sheet.cell(row + 1, 2, "Colour key").font = SECTION
    for offset, (label, font) in enumerate(
        [("Blue: hard-coded input", INPUT), ("Black: formula", FORMULA), ("Green: link to another sheet", LINK)]
    ):
        sheet.cell(row + 2 + offset, 2, label).font = font
    _widths(sheet, {"A": 2, "B": 44, "C": 34})


def _scalar(key: str, value: object) -> float | bool | None:
    if value is None or isinstance(value, bool | int | float):
        return value
    raise ValueError(f"{key} must be a single value to export.")


def _per_year_values(value: object, years: int) -> list[float]:
    if isinstance(value, list):
        return [float(item) for item in value]
    if isinstance(value, int | float):
        return [float(value)] * years
    raise ValueError("Per-year assumption is missing.")


def _title(sheet: Worksheet, title: str, subtitle: str) -> None:
    sheet.cell(1, 2, title).font = TITLE
    sheet.cell(2, 2, subtitle).font = Font(italic=True, color="FF8C8A84")
    sheet.sheet_view.showGridLines = False


def _headers(sheet: Worksheet, row: int, labels: list[str], *, start_column: int) -> None:
    for offset, label in enumerate(labels):
        cell = sheet.cell(row, start_column + offset, label)
        cell.font = BOLD
        cell.fill = HEADER_FILL


def _formula(sheet: Worksheet, ref: str, formula: str, number_format: str, *, bold: bool = False, total: bool = False) -> None:
    cell = sheet[ref]
    cell.value = formula
    cell.number_format = number_format
    cell.font = Font(bold=bold, color=FORMULA.color)
    if total:
        cell.border = TOTAL_BORDER


def _link(sheet: Worksheet, ref: str, formula: str, number_format: str) -> None:
    cell = sheet[ref]
    cell.value = formula
    cell.number_format = number_format
    cell.font = LINK


def _widths(sheet: Worksheet, widths: dict[str, float]) -> None:
    for letter, width in widths.items():
        sheet.column_dimensions[letter].width = width
