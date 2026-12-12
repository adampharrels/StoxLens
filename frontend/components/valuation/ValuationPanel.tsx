"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { AssumptionsForm } from "@/components/valuation/AssumptionsForm";
import { FootballField } from "@/components/valuation/FootballField";
import { HistoryRatios } from "@/components/valuation/HistoryRatios";
import { ProjectionTable } from "@/components/valuation/ProjectionTable";
import { SensitivityGrid } from "@/components/valuation/SensitivityGrid";
import { ValuationSummary } from "@/components/valuation/ValuationSummary";
import { exportValuation, getValuationInputs, refreshValuationInputs, runValuation } from "@/lib/api";
import type { AssumptionValue, DCFResponse, PricePoint, ValuationInputs } from "@/lib/types";
import { buildOverrides, fmtRate, sensitivityRange, tradingRange } from "@/lib/valuation";

interface Props {
  ticker: string;
  lastPrice: number | null;
  priceHistory: PricePoint[];
}

function fetchedLabel(value: string | null) {
  if (!value) return "not loaded";
  return new Date(value).toLocaleString("en-AU", { day: "2-digit", month: "short", year: "numeric" });
}

const errorMessage = (error: unknown, fallback: string) => (error instanceof Error ? error.message : fallback);

function saveFile(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

function exportFilename(ticker: string) {
  const today = new Date();
  const date = [today.getFullYear(), today.getMonth() + 1, today.getDate()].map((part) => String(part).padStart(2, "0")).join("-");
  return `${ticker.replace(/[^A-Za-z0-9._-]/g, "")}_DCF_${date}.xlsx`;
}

export function ValuationPanel({ ticker, lastPrice, priceHistory }: Props) {
  const [inputs, setInputs] = useState<ValuationInputs | null>(null);
  const [valuation, setValuation] = useState<DCFResponse | null>(null);
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [toggles, setToggles] = useState<Record<string, boolean>>({});
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});
  const [status, setStatus] = useState<"loading" | "idle" | "running" | "refreshing" | "exporting">("loading");
  // Overrides behind the valuation on screen; exports use these so the workbook matches what is shown.
  const [appliedOverrides, setAppliedOverrides] = useState<Record<string, AssumptionValue>>({});
  const [error, setError] = useState<string | null>(null);
  // Ignore responses that arrive after the user has moved to another ticker or started a newer request.
  const requestRef = useRef(0);

  const run = useCallback(
    async (overrides: Record<string, AssumptionValue>) => {
      const request = ++requestRef.current;
      setStatus("running");
      setError(null);
      try {
        const next = await runValuation(ticker, overrides);
        if (requestRef.current !== request) return;
        setValuation(next);
        setAppliedOverrides(overrides);
      } catch (runError) {
        if (requestRef.current !== request) return;
        setError(errorMessage(runError, "Valuation failed. Check the assumptions and try again."));
      } finally {
        if (requestRef.current === request) setStatus("idle");
      }
    },
    [ticker]
  );

  useEffect(() => {
    const request = ++requestRef.current;
    setInputs(null);
    setValuation(null);
    setAppliedOverrides({});
    setDrafts({});
    setToggles({});
    setFieldErrors({});
    setError(null);
    setStatus("loading");
    getValuationInputs(ticker)
      .then((loaded) => {
        if (requestRef.current !== request) return;
        setInputs(loaded);
        setStatus("idle");
        if (loaded.status === "ready") void run({});
      })
      .catch((loadError) => {
        if (requestRef.current !== request) return;
        setError(errorMessage(loadError, "Could not load valuation inputs."));
        setStatus("idle");
      });
  }, [ticker, run]);

  function onRun() {
    const { overrides, errors } = buildOverrides(drafts, toggles);
    setFieldErrors(errors);
    if (Object.keys(errors).length > 0) return;
    void run(overrides);
  }

  function onReset() {
    setDrafts({});
    setToggles({});
    setFieldErrors({});
    if (inputs?.status === "ready") {
      void run({});
    } else {
      setValuation(null);
    }
  }

  async function onRefresh() {
    const request = ++requestRef.current;
    setStatus("refreshing");
    setError(null);
    try {
      const loaded = await refreshValuationInputs(ticker);
      if (requestRef.current !== request) return;
      setInputs(loaded);
      setStatus("idle");
      const { overrides, errors } = buildOverrides(drafts, toggles);
      if (Object.keys(errors).length === 0) void run(overrides);
    } catch (refreshError) {
      if (requestRef.current !== request) return;
      setError(errorMessage(refreshError, "Could not load financial statements."));
      setStatus("idle");
    }
  }

  async function onExport() {
    setStatus("exporting");
    setError(null);
    try {
      saveFile(await exportValuation(ticker, appliedOverrides), exportFilename(ticker));
    } catch (exportError) {
      setError(errorMessage(exportError, "Excel export failed. Try again."));
    } finally {
      setStatus("idle");
    }
  }

  if (status === "loading") {
    return <div className="py-6 text-sm text-muted">Loading valuation inputs…</div>;
  }
  if (!inputs) {
    return (
      <div className="py-6 text-sm text-red" role="alert">
        {error ?? "Valuation inputs are unavailable."}
      </div>
    );
  }

  const busy = status === "running" || status === "refreshing" || status === "exporting";
  const currency = valuation?.currency || inputs.currency;
  const assumptions = valuation?.assumptions ?? inputs.assumptions;
  const result = valuation?.result;
  const dcfRange = result ? sensitivityRange(result.sensitivity) : null;
  const marketRange = tradingRange(priceHistory);
  const hasEdits = Object.keys(drafts).length > 0 || Object.keys(toggles).length > 0;

  return (
    <div className="space-y-6 py-4">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border pb-3">
        <div className="text-xs text-muted">
          {inputs.status === "ready"
            ? `Statements: ${inputs.source} · loaded ${fetchedLabel(inputs.fetched_at)} · ${inputs.currency}`
            : inputs.message}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            className="h-8 border border-border px-3 text-sm text-secondary hover:border-accent disabled:opacity-50"
            disabled={busy}
            onClick={onRefresh}
            title="Uses four Alpha Vantage requests"
          >
            {status === "refreshing" ? "Loading…" : inputs.status === "ready" ? "Refresh statements" : "Load statements"}
          </button>
          <button
            type="button"
            className="h-8 border border-border px-3 text-sm text-secondary hover:border-accent disabled:opacity-50"
            disabled={busy || !hasEdits}
            onClick={onReset}
          >
            Reset
          </button>
          <button
            type="button"
            className="h-8 border border-accent px-3 text-sm text-accent hover:bg-accent hover:text-white disabled:opacity-50"
            disabled={busy}
            onClick={onRun}
          >
            {status === "running" ? "Running…" : "Run valuation"}
          </button>
          <button
            type="button"
            className="h-8 border border-border px-3 text-sm text-secondary hover:border-accent disabled:opacity-50"
            disabled={busy || !result}
            onClick={onExport}
            title={hasEdits ? "Exports the last valuation run; run again to include unsaved edits" : "Download an Excel model with live formulas"}
          >
            {status === "exporting" ? "Exporting…" : "Export to Excel"}
          </button>
        </div>
      </div>

      {error && (
        <div className="text-sm text-red" role="alert">
          {error}
        </div>
      )}

      <div className="grid gap-8 xl:grid-cols-[minmax(0,1.15fr)_minmax(0,1fr)]">
        <AssumptionsForm
          assumptions={assumptions}
          drafts={drafts}
          toggles={toggles}
          errors={fieldErrors}
          disabled={busy}
          onDraftChange={(key, text) => setDrafts((current) => ({ ...current, [key]: text }))}
          onToggle={(key, value) => setToggles((current) => ({ ...current, [key]: value }))}
        />
        {result ? (
          <ValuationSummary result={result} currency={currency} lastPrice={lastPrice} />
        ) : (
          <div className="text-sm leading-6 text-secondary">
            {inputs.status === "ready"
              ? "Run the valuation to see results."
              : "Load statements from the provider, or fill in the fields marked Required and run the valuation."}
          </div>
        )}
      </div>

      {result && (
        <>
          <ProjectionTable projection={result.projection} currency={currency} />
          <div className="grid gap-8 xl:grid-cols-2">
            <SensitivityGrid
              sensitivity={result.sensitivity}
              baseWacc={result.wacc.wacc}
              baseGrowth={result.terminal_value.growth_rate}
            />
            <FootballField
              currency={currency}
              lastPrice={lastPrice}
              bars={[
                ...(dcfRange
                  ? [
                      {
                        label: `DCF (WACC ${fmtRate(result.wacc.wacc)} ± 1%)`,
                        range: dcfRange,
                        marker: result.bridge.value_per_share
                      }
                    ]
                  : []),
                ...(marketRange ? [{ label: "52-week trading range", range: marketRange }] : [])
              ]}
            />
          </div>
        </>
      )}

      <HistoryRatios history={inputs.history} source={inputs.source} />
    </div>
  );
}
