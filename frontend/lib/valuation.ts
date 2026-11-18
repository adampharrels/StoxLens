import type { AssumptionValue, DCFResult, PricePoint } from "@/lib/types";

// How each assumption is shown and typed. Rates are entered as percentages and money in millions,
// because that is how analysts read them; the API always receives raw decimals and currency units.
export type FieldKind = "percent" | "millions" | "number" | "multiple" | "integer" | "boolean";

export const FIELD_KINDS: Record<string, FieldKind> = {
  base_revenue: "millions",
  revenue_growth: "percent",
  ebit_margin: "percent",
  tax_rate: "percent",
  da_pct_revenue: "percent",
  capex_pct_revenue: "percent",
  nwc_pct_revenue: "percent",
  risk_free_rate: "percent",
  beta: "number",
  equity_risk_premium: "percent",
  pre_tax_cost_of_debt: "percent",
  market_cap: "millions",
  total_debt: "millions",
  cash: "millions",
  shares_outstanding: "millions",
  terminal_growth: "percent",
  exit_multiple: "multiple",
  years: "integer",
  mid_year: "boolean"
};

export const ASSUMPTION_GROUPS: Array<{ title: string; keys: string[] }> = [
  {
    title: "Operating",
    keys: ["base_revenue", "revenue_growth", "ebit_margin", "tax_rate", "da_pct_revenue", "capex_pct_revenue", "nwc_pct_revenue"]
  },
  { title: "Cost of capital", keys: ["risk_free_rate", "beta", "equity_risk_premium", "pre_tax_cost_of_debt"] },
  { title: "Capital structure", keys: ["market_cap", "total_debt", "cash", "shares_outstanding"] },
  { title: "Terminal value and timing", keys: ["terminal_growth", "exit_multiple", "years", "mid_year"] }
];

const PER_YEAR_FIELDS = new Set(["revenue_growth", "ebit_margin"]);
const OPTIONAL_FIELDS = new Set(["exit_multiple"]);

export const UNIT_SUFFIX: Record<FieldKind, string> = {
  percent: "%",
  millions: "M",
  number: "",
  multiple: "x",
  integer: "yrs",
  boolean: ""
};

function trim(value: number, decimals: number): string {
  return String(Number(value.toFixed(decimals)));
}

function toInput(kind: FieldKind, value: number): string {
  if (kind === "percent") return trim(value * 100, 2);
  if (kind === "millions") return trim(value / 1e6, 1);
  if (kind === "integer") return String(Math.round(value));
  return trim(value, 2);
}

export function formatAssumption(key: string, value: AssumptionValue): string {
  const kind = FIELD_KINDS[key] ?? "number";
  if (value === null || typeof value === "boolean") return "";
  if (Array.isArray(value)) return value.map((item) => toInput(kind, item)).join(", ");
  return toInput(kind, value);
}

export type ParsedAssumption = { value: AssumptionValue; error?: undefined } | { value?: undefined; error: string };

function parseNumber(kind: FieldKind, text: string): number | null {
  const number = Number(text.replace(/[,%$\s]/g, ""));
  if (text.trim() === "" || !Number.isFinite(number)) return null;
  if (kind === "percent") return number / 100;
  if (kind === "millions") return number * 1e6;
  return number;
}

export function parseAssumption(key: string, text: string): ParsedAssumption {
  const kind = FIELD_KINDS[key] ?? "number";
  const trimmed = text.trim();
  if (trimmed === "") {
    return OPTIONAL_FIELDS.has(key) ? { value: null } : { error: "Enter a value." };
  }

  if (PER_YEAR_FIELDS.has(key) && trimmed.includes(",")) {
    const values = trimmed.split(",").map((part) => parseNumber(kind, part));
    if (values.some((value) => value === null)) return { error: "Use numbers separated by commas, one per year." };
    return { value: values as number[] };
  }

  const value = parseNumber(kind, trimmed);
  if (value === null) return { error: "Enter a number." };
  if (kind === "integer" && (!Number.isInteger(value) || value < 1)) return { error: "Enter a whole number of years." };
  return { value };
}

export function buildOverrides(
  drafts: Record<string, string>,
  toggles: Record<string, boolean>
): { overrides: Record<string, AssumptionValue>; errors: Record<string, string> } {
  const overrides: Record<string, AssumptionValue> = { ...toggles };
  const errors: Record<string, string> = {};
  for (const [key, text] of Object.entries(drafts)) {
    const parsed = parseAssumption(key, text);
    if (parsed.error !== undefined) {
      errors[key] = parsed.error;
    } else {
      overrides[key] = parsed.value;
    }
  }
  return { overrides, errors };
}

export interface Range {
  low: number;
  high: number;
}

export function sensitivityRange(sensitivity: DCFResult["sensitivity"]): Range | null {
  const values = sensitivity.value_per_share.flat().filter((value): value is number => value !== null);
  if (values.length === 0) return null;
  return { low: Math.min(...values), high: Math.max(...values) };
}

export function tradingRange(history: PricePoint[], days = 252): Range | null {
  const recent = history.slice(-days);
  if (recent.length === 0) return null;
  return {
    low: Math.min(...recent.map((point) => point.low ?? point.close)),
    high: Math.max(...recent.map((point) => point.high ?? point.close))
  };
}

// Display helpers. Negative money uses accounting parentheses, as in a banker's model.
export const fmtMillions = (value: number): string => {
  const formatted = Math.abs(value / 1e6).toLocaleString("en-AU", { maximumFractionDigits: 0 });
  return value < 0 ? `(${formatted})` : formatted;
};

export const fmtRate = (value: number | null | undefined, decimals = 1): string =>
  typeof value === "number" && Number.isFinite(value) ? `${(value * 100).toFixed(decimals)}%` : "–";

export const fmtPerShare = (value: number, currency: string): string =>
  `${currency ? `${currency} ` : ""}${value.toFixed(2)}`;
