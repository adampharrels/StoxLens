import type {
  AssumptionValue,
  DCFResponse,
  IntradayAlertsResponse,
  PricePoint,
  ReportListItem,
  ResearchResponse,
  ResearchResult,
  SignalSnapshot,
  TriageResponse,
  ValuationInputs,
  WatchlistItem
} from "@/lib/types";

export interface WatchlistPayload {
  ticker: string;
  watch_reason?: string;
  main_risk?: string;
  change_my_mind?: string;
}

const BROWSER_API_URL = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";
const SERVER_API_URL = process.env.SERVER_API_URL ?? BROWSER_API_URL;

const apiUrl = () => (typeof window === "undefined" ? SERVER_API_URL : BROWSER_API_URL);

const wsUrl = (path: string) => {
  const url = new URL(path, BROWSER_API_URL);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  return url.toString();
};

export class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

async function getJson<T>(path: string): Promise<T> {
  const res = await fetch(`${apiUrl()}${path}`, { cache: "no-store" });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new ApiError(res.status, body.detail ?? `API request failed: ${res.status}`);
  }
  return res.json();
}

async function postJson<T>(path: string, body?: unknown): Promise<T> {
  const res = await fetch(`${apiUrl()}${path}`, {
    method: "POST",
    cache: "no-store",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new ApiError(res.status, body.detail ?? `API request failed: ${res.status}`);
  }
  return res.json();
}

async function putJson<T>(path: string, body?: unknown): Promise<T> {
  const res = await fetch(`${apiUrl()}${path}`, {
    method: "PUT",
    cache: "no-store",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new ApiError(res.status, body.detail ?? `API request failed: ${res.status}`);
  }
  return res.json();
}

async function deleteJson(path: string): Promise<void> {
  const res = await fetch(`${apiUrl()}${path}`, { method: "DELETE", cache: "no-store" });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new ApiError(res.status, body.detail ?? `API request failed: ${res.status}`);
  }
}

export const getResearch = (ticker: string) => getJson<ResearchResult>(`/api/research/${encodeURIComponent(ticker)}`);

export const runResearch = (ticker: string) => postJson<ResearchResponse>(`/api/research/${encodeURIComponent(ticker)}/run`);

export const getLiveCandleStreamUrl = (ticker: string) => wsUrl(`/ws/candles?ticker=${encodeURIComponent(ticker)}`);

export const getChart = (ticker: string, range = "1y", interval = "1d") => {
  const query = new URLSearchParams({ range, interval });
  return getJson<PricePoint[]>(`/api/chart/${encodeURIComponent(ticker)}?${query.toString()}`);
};

export const generateResearch = (ticker: string) =>
  postJson<ResearchResponse>(`/api/research/${encodeURIComponent(ticker)}/generate`);

export const getReports = () => getJson<ReportListItem[]>("/api/reports");

export const getCompare = (tickers: string[] = ["AAPL", "MSFT", "IBM"]) => {
  const query = new URLSearchParams({ tickers: tickers.join(",") });
  return getJson<Record<string, SignalSnapshot>>(`/api/compare?${query.toString()}`);
};

export const getWatchlist = () => getJson<WatchlistItem[]>("/api/watchlist");

export const addWatchlistItem = (payload: WatchlistPayload) => postJson<WatchlistItem>("/api/watchlist", payload);

export const updateWatchlistItem = (ticker: string, payload: WatchlistPayload) =>
  putJson<WatchlistItem>(`/api/watchlist/${encodeURIComponent(ticker)}`, payload);

export const removeWatchlistItem = (ticker: string) => deleteJson(`/api/watchlist/${encodeURIComponent(ticker)}`);

export const getTriage = () => getJson<TriageResponse>("/api/triage");

export const getIntradayAlerts = () => getJson<IntradayAlertsResponse>("/api/alerts/intraday");

export const runTriage = () => postJson<TriageResponse>("/api/triage/run");

export const getValuationInputs = (ticker: string) =>
  getJson<ValuationInputs>(`/api/valuation/${encodeURIComponent(ticker)}/inputs`);

export const refreshValuationInputs = (ticker: string) =>
  postJson<ValuationInputs>(`/api/valuation/${encodeURIComponent(ticker)}/refresh`);

export const runValuation = (ticker: string, overrides: Record<string, AssumptionValue> = {}) =>
  postJson<DCFResponse>(`/api/valuation/${encodeURIComponent(ticker)}/dcf`, { overrides });

export async function exportValuation(ticker: string, overrides: Record<string, AssumptionValue> = {}): Promise<Blob> {
  const res = await fetch(`${apiUrl()}/api/valuation/${encodeURIComponent(ticker)}/export`, {
    method: "POST",
    cache: "no-store",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ overrides })
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new ApiError(res.status, body.detail ?? `Export failed: ${res.status}`);
  }
  return res.blob();
}
