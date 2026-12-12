import { describe, expect, it } from "vitest";
import {
  buildOverrides,
  fmtMillions,
  fmtRate,
  formatAssumption,
  parseAssumption,
  sensitivityRange,
  tradingRange
} from "@/lib/valuation";

describe("formatAssumption", () => {
  it("shows rates as percentages and money in millions", () => {
    expect(formatAssumption("tax_rate", 0.25)).toBe("25");
    expect(formatAssumption("base_revenue", 67_536_000_000)).toBe("67536");
    expect(formatAssumption("beta", 0.764)).toBe("0.76");
    expect(formatAssumption("years", 5)).toBe("5");
  });

  it("joins per-year values and leaves missing values blank", () => {
    expect(formatAssumption("revenue_growth", [0.03718, 0.025])).toBe("3.72, 2.5");
    expect(formatAssumption("market_cap", null)).toBe("");
  });
});

describe("parseAssumption", () => {
  it("converts typed units back to the raw values the API expects", () => {
    expect(parseAssumption("tax_rate", "25")).toEqual({ value: 0.25 });
    expect(parseAssumption("cash", "13,641")).toEqual({ value: 13_641_000_000 });
    expect(parseAssumption("exit_multiple", "12")).toEqual({ value: 12 });
  });

  it("accepts one value per year for growth and margin", () => {
    const parsed = parseAssumption("revenue_growth", "5, 4, 3");
    expect(parsed.value).toHaveLength(3);
    expect((parsed.value as number[])[2]).toBeCloseTo(0.03);
  });

  it("allows clearing only optional fields", () => {
    expect(parseAssumption("exit_multiple", " ")).toEqual({ value: null });
    expect(parseAssumption("beta", "")).toEqual({ error: "Enter a value." });
  });

  it("rejects text, bad lists and fractional years", () => {
    expect(parseAssumption("beta", "high")).toEqual({ error: "Enter a number." });
    expect(parseAssumption("ebit_margin", "20, x")).toEqual({ error: "Use numbers separated by commas, one per year." });
    expect(parseAssumption("years", "2.5")).toEqual({ error: "Enter a whole number of years." });
  });
});

describe("buildOverrides", () => {
  it("collects valid edits and reports invalid ones per field", () => {
    const { overrides, errors } = buildOverrides({ terminal_growth: "2", beta: "abc" }, { mid_year: true });

    expect(overrides).toEqual({ terminal_growth: 0.02, mid_year: true });
    expect(errors).toEqual({ beta: "Enter a number." });
  });
});

describe("ranges", () => {
  it("spans the finite sensitivity cells", () => {
    const range = sensitivityRange({
      wacc_values: [0.08, 0.09],
      growth_values: [0.02, 0.03],
      value_per_share: [
        [120, null],
        [90, 110]
      ]
    });
    expect(range).toEqual({ low: 90, high: 120 });
  });

  it("uses intraday highs and lows over the last year when available", () => {
    const range = tradingRange([
      { date: "2026-01-01", close: 100, high: 104, low: 97 },
      { date: "2026-01-02", close: 102 }
    ]);
    expect(range).toEqual({ low: 97, high: 104 });
  });
});

describe("display formatting", () => {
  it("uses accounting parentheses for negative money", () => {
    expect(fmtMillions(-1_091_000_000)).toBe("(1,091)");
    expect(fmtMillions(67_536_000_000)).toBe("67,536");
  });

  it("shows a dash for missing rates", () => {
    expect(fmtRate(0.0372)).toBe("3.7%");
    expect(fmtRate(null)).toBe("–");
  });
});
