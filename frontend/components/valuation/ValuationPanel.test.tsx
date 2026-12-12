import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ValuationPanel } from "@/components/valuation/ValuationPanel";
import { exportValuation, getValuationInputs, refreshValuationInputs, runValuation } from "@/lib/api";
import type { Assumption, DCFResponse, ValuationInputs } from "@/lib/types";

vi.mock("@/lib/api", () => ({
  exportValuation: vi.fn(),
  getValuationInputs: vi.fn(),
  refreshValuationInputs: vi.fn(),
  runValuation: vi.fn()
}));

const mockedInputs = vi.mocked(getValuationInputs);
const mockedRefresh = vi.mocked(refreshValuationInputs);
const mockedRun = vi.mocked(runValuation);
const mockedExport = vi.mocked(exportValuation);

const assumption = (key: string, label: string, value: Assumption["value"], source: Assumption["source"] = "historical"): Assumption => ({
  key,
  label,
  value,
  source,
  note: `${label} note`
});

const assumptions: Assumption[] = [
  assumption("base_revenue", "Base revenue", 100_000_000),
  assumption("revenue_growth", "Revenue growth", [0.1, 0.1]),
  assumption("terminal_growth", "Terminal growth", 0.02, "default"),
  assumption("beta", "Beta", 1.2, "market"),
  assumption("mid_year", "Mid-year convention", false, "default")
];

const readyInputs: ValuationInputs = {
  ticker: "IBM",
  status: "ready",
  message: null,
  currency: "USD",
  source: "Alpha Vantage",
  fetched_at: "2026-11-18T00:00:00Z",
  assumptions,
  history: [
    {
      fiscal_year_end: "2025-12-31",
      revenue: 67_536_000_000,
      revenue_growth: 0.0762,
      operating_margin: 0.185,
      effective_tax_rate: -0.023,
      da_pct_revenue: 0.074,
      capex_pct_revenue: 0.016,
      nwc_pct_revenue: 0.209
    }
  ]
};

const dcf: DCFResponse = {
  ticker: "IBM",
  currency: "USD",
  assumptions,
  result: {
    projection: [1, 2].map((year) => ({
      year,
      revenue: 110_000_000 * year,
      revenue_growth: 0.1,
      ebit: 22_000_000,
      ebit_margin: 0.2,
      taxes: 5_500_000,
      nopat: 16_500_000,
      da: 5_500_000,
      ebitda: 27_500_000,
      capex: 6_600_000,
      change_in_nwc: 1_000_000,
      ufcf: 14_400_000,
      discount_period: year,
      discount_factor: 1 / 1.1 ** year,
      pv_ufcf: 13_090_909
    })),
    wacc: { cost_of_equity: 0.1, after_tax_cost_of_debt: 0.0375, equity_weight: 1, debt_weight: 0, wacc: 0.1 },
    terminal_value: {
      growth_rate: 0.02,
      value: 201_960_000,
      discount_period: 2,
      present_value: 166_909_091,
      implied_exit_multiple: 6.68,
      exit_multiple: null,
      exit_multiple_value: null,
      exit_multiple_implied_growth: null
    },
    bridge: {
      pv_ufcf: 26_181_818,
      pv_terminal_value: 166_909_091,
      enterprise_value: 193_090_909,
      total_debt: 0,
      cash: 20_000_000,
      net_debt: -20_000_000,
      equity_value: 213_090_909,
      shares_outstanding: 10_000_000,
      value_per_share: 21.31,
      terminal_value_share: 0.864
    },
    sensitivity: {
      wacc_values: [0.095, 0.1, 0.105],
      growth_values: [0.015, 0.02, 0.025],
      value_per_share: [
        [21, 22.5, 24],
        [20, 21.31, 22.8],
        [19, 20.2, 21.4]
      ]
    },
    checks: [{ code: "terminal_value_heavy", severity: "warning", message: "Terminal value is 86% of enterprise value." }]
  }
};

beforeEach(() => {
  mockedInputs.mockReset();
  mockedRefresh.mockReset();
  mockedRun.mockReset();
  mockedExport.mockReset();
});

afterEach(cleanup);

describe("ValuationPanel", () => {
  it("runs the DCF automatically when statements are saved", async () => {
    mockedInputs.mockResolvedValue(readyInputs);
    mockedRun.mockResolvedValue(dcf);

    render(<ValuationPanel ticker="IBM" lastPrice={25} priceHistory={[]} />);

    expect(await screen.findByText("Implied value per share")).toBeTruthy();
    expect(mockedRun).toHaveBeenCalledWith("IBM", {});
    expect(screen.getAllByText("USD 21.31").length).toBeGreaterThan(0);
    expect(screen.getByText(/DCF value is 14\.8% below it/)).toBeTruthy();  // 21.31 / 25 - 1
    expect(screen.getByText(/Terminal value is 86% of enterprise value/)).toBeTruthy();
    expect(screen.getByText("FY2025")).toBeTruthy();
    expect(screen.getByText("Base revenue note")).toBeTruthy();
  });

  it("asks for manual entry when no statements are saved", async () => {
    mockedInputs.mockResolvedValue({
      ...readyInputs,
      status: "no_statements",
      message: "No financial statements saved yet.",
      currency: "",
      source: null,
      fetched_at: null,
      assumptions: [assumption("base_revenue", "Base revenue", null, "missing")],
      history: []
    });

    render(<ValuationPanel ticker="BHP.AX" lastPrice={45} priceHistory={[]} />);

    expect(await screen.findByText("No financial statements saved yet.")).toBeTruthy();
    expect(screen.getByPlaceholderText("Required")).toBeTruthy();
    expect(screen.getByText("Load statements")).toBeTruthy();
    expect(mockedRun).not.toHaveBeenCalled();
  });

  it("sends edits in raw units and marks them as user inputs", async () => {
    mockedInputs.mockResolvedValue(readyInputs);
    mockedRun.mockResolvedValue(dcf);
    render(<ValuationPanel ticker="IBM" lastPrice={20} priceHistory={[]} />);
    await screen.findByText("Implied value per share");

    fireEvent.change(screen.getByLabelText("Terminal growth"), { target: { value: "2.5" } });
    fireEvent.click(screen.getByLabelText("Mid-year convention"));
    expect(screen.getAllByText("Edited. Run the valuation to apply.")).toHaveLength(2);
    fireEvent.click(screen.getByText("Run valuation"));

    await waitFor(() => expect(mockedRun).toHaveBeenLastCalledWith("IBM", { terminal_growth: 0.025, mid_year: true }));
  });

  it("blocks the run and explains invalid fields", async () => {
    mockedInputs.mockResolvedValue(readyInputs);
    mockedRun.mockResolvedValue(dcf);
    render(<ValuationPanel ticker="IBM" lastPrice={20} priceHistory={[]} />);
    await screen.findByText("Implied value per share");
    mockedRun.mockClear();

    fireEvent.change(screen.getByLabelText("Beta"), { target: { value: "high" } });
    fireEvent.click(screen.getByText("Run valuation"));

    expect(screen.getByText("Enter a number.")).toBeTruthy();
    expect(mockedRun).not.toHaveBeenCalled();
  });

  it("exports the valuation on screen, not unsaved edits, as an xlsx download", async () => {
    mockedInputs.mockResolvedValue(readyInputs);
    mockedRun.mockResolvedValue(dcf);
    mockedExport.mockResolvedValue(new Blob(["xlsx"]));
    const createObjectURL = vi.fn(() => "blob:model");
    const revokeObjectURL = vi.fn();
    Object.assign(URL, { createObjectURL, revokeObjectURL });
    const clicked: string[] = [];
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
      clicked.push(this.download);
    });
    render(<ValuationPanel ticker="IBM" lastPrice={25} priceHistory={[]} />);
    await screen.findByText("Implied value per share");

    fireEvent.change(screen.getByLabelText("Terminal growth"), { target: { value: "3" } });
    fireEvent.click(screen.getByText("Run valuation"));
    await waitFor(() => expect(mockedRun).toHaveBeenLastCalledWith("IBM", { terminal_growth: 0.03 }));
    fireEvent.change(screen.getByLabelText("Beta"), { target: { value: "1.5" } });
    fireEvent.click(await screen.findByText("Export to Excel"));

    await waitFor(() => expect(mockedExport).toHaveBeenCalledWith("IBM", { terminal_growth: 0.03 }));
    await waitFor(() => expect(clicked).toHaveLength(1));
    expect(clicked[0]).toMatch(/^IBM_DCF_\d{4}-\d{2}-\d{2}\.xlsx$/);
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:model");
    click.mockRestore();
  });

  it("explains a failed export", async () => {
    mockedInputs.mockResolvedValue(readyInputs);
    mockedRun.mockResolvedValue(dcf);
    mockedExport.mockRejectedValue(new Error("Provide values for: Base revenue."));
    render(<ValuationPanel ticker="IBM" lastPrice={25} priceHistory={[]} />);
    await screen.findByText("Implied value per share");

    fireEvent.click(screen.getByText("Export to Excel"));

    expect((await screen.findByRole("alert")).textContent).toContain("Provide values for");
  });

  it("shows the server's explanation when the valuation is rejected", async () => {
    mockedInputs.mockResolvedValue(readyInputs);
    mockedRun.mockRejectedValue(new Error("WACC (10.00%) must be greater than terminal growth (12.00%)"));

    render(<ValuationPanel ticker="IBM" lastPrice={20} priceHistory={[]} />);

    expect((await screen.findByRole("alert")).textContent).toContain("must be greater than terminal growth");
  });
});
