export interface SignalSnapshot {
  return_1m: number;
  return_3m: number;
  return_6m: number;
  return_12m: number;
  volatility_30d: number;
  volatility_90d: number;
  max_drawdown: number;
  ma_signal: "above_both" | "above_50_only" | "below_both";
  rsi: number;
  volume_trend: number;
  momentum_score: number;
  trend_score: number;
  risk_score: number;
  data_quality_score: number;
  as_of_date: string;
}

export interface ResearchReport {
  id: string;
  ticker: string;
  summary: string;
  positive_signals: string[];
  negative_signals: string[];
  risks: string[];
  data_quality_notes: string[];
  questions_for_research: string[];
  overall_view: "Watchlist" | "Needs Review" | "Weak Signal";
  model_used: string;
  prompt_version: string;
  created_at: string;
  signal_snapshot: SignalSnapshot;
}

export interface PricePoint {
  date: string;
  open?: number;
  high?: number;
  low?: number;
  close: number;
  volume?: number;
  adj_close?: number;
}

export interface LiveCandle {
  type: "bar";
  ticker: string;
  timestamp: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  trade_count: number;
  vwap: number;
  source: string;
}

export interface LiveStreamStatus {
  type: "status";
  ticker?: string;
  message: string;
}

export interface LiveStreamError {
  type: "error";
  ticker?: string;
  message: string;
  code?: number | string;
  source?: string;
}

export interface Fundamentals {
  market_cap: number | null;
  pe_ratio: number | null;
  eps: number | null;
  revenue_ttm: number | null;
  revenue_growth_yoy: number | null;
  profit_margin: number | null;
  debt_to_equity: number | null;
  dividend_yield: number | null;
}

export interface ResearchResponse {
  ticker: string;
  company_name: string;
  exchange: string;
  sector: string;
  industry: string;
  currency: string;
  price: number;
  price_change_pct: number;
  fundamentals: Fundamentals;
  data_source?: string;
  fetched_at?: string;
  trading_days?: number;
  prompt_version?: string;
  model_used?: string;
  signals: SignalSnapshot;
  latest_report: ResearchReport | null;
  price_history: PricePoint[];
}

export interface NoSnapshotResponse {
  ticker: string;
  status: "no_snapshot";
  message: string;
}

export type ResearchResult = ResearchResponse | NoSnapshotResponse;

export interface ReportListItem {
  id: string;
  ticker: string;
  created_at: string;
  summary: string;
  overall_view: string;
}

export interface WatchlistItem {
  ticker: string;
  signal: string;
  watch_reason: string;
  main_risk: string;
  change_my_mind: string;
  last_check_status: "ok" | "data_issue" | null;
  last_check_message: string | null;
  last_checked_at: string | null;
  created_at: string;
}

export interface TriageReason {
  code: string;
  label: string;
  detail: string;
  impact: number;
}

export interface NewsArticle {
  title: string;
  url: string;
  source: string;
  published_at: string;
  category: string;
  impact: number;
}

export interface WatchNote {
  ticker: string;
  watch_reason: string;
  main_risk: string;
  change_my_mind: string;
}

export interface TriageChange {
  previous_attention_score: number | null;
  previous_severity: "Low" | "Medium" | "High" | null;
  previous_created_at: string | null;
  score_delta: number;
  severity_changed: boolean;
  new_reasons: string[];
  removed_reasons: string[];
  details: string[];
}

export interface TriageItem {
  ticker: string;
  status: "ok" | "not_checked" | "data_issue";
  issue_message: string | null;
  last_checked_at: string | null;
  attention_score: number | null;
  severity: "Low" | "Medium" | "High" | null;
  price: number | null;
  price_change_pct: number | null;
  as_of_date: string | null;
  reasons: TriageReason[];
  news: NewsArticle[];
  metrics: Record<string, number | string>;
  watch_note?: WatchNote;
  changes: TriageChange | null;
}

export interface TriageResponse {
  generated_at: string;
  items: TriageItem[];
}

export type AssumptionSource = "historical" | "market" | "default" | "user" | "missing";
export type AssumptionValue = number | boolean | number[] | null;

export interface Assumption {
  key: string;
  label: string;
  value: AssumptionValue;
  source: AssumptionSource;
  note: string;
}

export interface HistoricalYear {
  fiscal_year_end: string;
  revenue: number;
  revenue_growth: number | null;
  operating_margin: number | null;
  effective_tax_rate: number | null;
  da_pct_revenue: number | null;
  capex_pct_revenue: number | null;
  nwc_pct_revenue: number | null;
}

export interface ValuationInputs {
  ticker: string;
  status: "ready" | "no_statements";
  message: string | null;
  currency: string;
  source: string | null;
  fetched_at: string | null;
  assumptions: Assumption[];
  history: HistoricalYear[];
}

export interface DCFProjectionYear {
  year: number;
  revenue: number;
  revenue_growth: number;
  ebit: number;
  ebit_margin: number;
  taxes: number;
  nopat: number;
  da: number;
  ebitda: number;
  capex: number;
  change_in_nwc: number;
  ufcf: number;
  discount_period: number;
  discount_factor: number;
  pv_ufcf: number;
}

export interface DCFResult {
  projection: DCFProjectionYear[];
  wacc: {
    cost_of_equity: number;
    after_tax_cost_of_debt: number;
    equity_weight: number;
    debt_weight: number;
    wacc: number;
  };
  terminal_value: {
    growth_rate: number;
    value: number;
    discount_period: number;
    present_value: number;
    implied_exit_multiple: number | null;
    exit_multiple: number | null;
    exit_multiple_value: number | null;
    exit_multiple_implied_growth: number | null;
  };
  bridge: {
    pv_ufcf: number;
    pv_terminal_value: number;
    enterprise_value: number;
    total_debt: number;
    cash: number;
    net_debt: number;
    equity_value: number;
    shares_outstanding: number;
    value_per_share: number;
    terminal_value_share: number | null;
  };
  sensitivity: {
    wacc_values: number[];
    growth_values: number[];
    value_per_share: Array<Array<number | null>>;
  };
  checks: Array<{ code: string; severity: "warning" | "info"; message: string }>;
}

export interface DCFResponse {
  ticker: string;
  currency: string;
  assumptions: Assumption[];
  result: DCFResult;
}

export interface IntradayAlert {
  alert_id: string;
  ticker: string;
  minute: string;
  code: string;
  label: string;
  detail: string;
  impact: number;
}

export interface IntradayAlertsResponse {
  streaming_enabled: boolean;
  alerts: IntradayAlert[];
}
