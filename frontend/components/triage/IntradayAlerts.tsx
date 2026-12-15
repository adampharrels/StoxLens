"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { getIntradayAlerts } from "@/lib/api";
import type { IntradayAlertsResponse } from "@/lib/types";

const REFRESH_MS = 30_000;

function minuteLabel(value: string) {
  return new Date(value).toLocaleString("en-AU", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" });
}

// Alerts come from the Kafka pipeline (bars -> intraday-alerts -> alert-store). Without streaming the
// section stays hidden, so the Today page looks the same as before.
export function IntradayAlerts() {
  const [data, setData] = useState<IntradayAlertsResponse | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    async function load() {
      try {
        const next = await getIntradayAlerts();
        if (!active) return;
        setData(next);
        setError(null);
      } catch (loadError) {
        if (active) setError(loadError instanceof Error ? loadError.message : "Could not load intraday alerts.");
      }
    }
    void load();
    const timer = setInterval(load, REFRESH_MS);
    return () => {
      active = false;
      clearInterval(timer);
    };
  }, []);

  if (!data) {
    // A failed first request must not look the same as streaming being off.
    return error ? (
      <div className="mb-6 max-w-[820px] text-xs text-red" role="alert">
        Intraday alerts unavailable: {error}
      </div>
    ) : null;
  }
  if (!data.streaming_enabled) return null;

  return (
    <section className="mb-6 max-w-[820px] border-y border-border py-4">
      <div className="mb-2 flex items-baseline justify-between gap-4">
        <h2 className="text-sm font-medium uppercase tracking-[0.14em] text-secondary">Intraday alerts</h2>
        <span className="text-xs text-muted">Live from Kafka · last 24 hours · refreshes every 30s</span>
      </div>
      {error && (
        <div className="mb-2 text-xs text-red" role="alert">
          {error}
        </div>
      )}
      {data.alerts.length === 0 ? (
        <div className="text-sm text-secondary">No intraday alerts in the last 24 hours.</div>
      ) : (
        <ul>
          {data.alerts.map((alert) => (
            <li key={alert.alert_id} className="grid grid-cols-[110px_72px_minmax(0,1fr)] gap-3 border-b border-border py-2 text-sm">
              <span className="numeric text-xs text-muted">{minuteLabel(alert.minute)}</span>
              <Link href={`/research/${alert.ticker}`} prefetch={false} className="font-mono font-medium hover:underline">
                {alert.ticker}
              </Link>
              <span>
                <span className="font-medium text-primary">{alert.label}</span>
                <span className="text-secondary"> · {alert.detail}</span>
              </span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
