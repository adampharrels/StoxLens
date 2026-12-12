import type { DCFResult } from "@/lib/types";
import { fmtMillions, fmtPerShare, fmtRate } from "@/lib/valuation";

interface Props {
  result: DCFResult;
  currency: string;
  lastPrice: number | null;
}

function Row({ label, value, strong = false, note }: { label: string; value: string; strong?: boolean; note?: string }) {
  return (
    <div className={`flex justify-between gap-4 border-b border-border py-1.5 text-sm ${strong ? "font-medium text-primary" : ""}`}>
      <span className={strong ? "" : "text-secondary"}>
        {label}
        {note && <span className="ml-2 text-xs text-muted">{note}</span>}
      </span>
      <span className="numeric">{value}</span>
    </div>
  );
}

export function ValuationSummary({ result, currency, lastPrice }: Props) {
  const { bridge, wacc, terminal_value: terminal } = result;
  const gap = lastPrice ? bridge.value_per_share / lastPrice - 1 : null;
  const years = result.projection.length;

  return (
    <div className="space-y-5">
      <div>
        <div className="label">Implied value per share</div>
        <div className="numeric mt-1 text-xl font-medium">{fmtPerShare(bridge.value_per_share, currency)}</div>
        {lastPrice !== null && gap !== null && (
          <div className="mt-1 text-xs text-muted">
            Last price {fmtPerShare(lastPrice, currency)} · DCF value is {fmtRate(Math.abs(gap))} {gap >= 0 ? "above" : "below"} it.
            This is a model output, not a recommendation.
          </div>
        )}
      </div>

      {result.checks.length > 0 && (
        <ul className="space-y-1 text-xs leading-5">
          {result.checks.map((check) => (
            <li key={check.code} className={check.severity === "warning" ? "text-amber" : "text-muted"}>
              {check.severity === "warning" ? "Check: " : "Note: "}
              {check.message}
            </li>
          ))}
        </ul>
      )}

      <section>
        <div className="label mb-1">Enterprise value to equity value ({currency || "currency"} M)</div>
        <Row label="PV of free cash flow" value={fmtMillions(bridge.pv_ufcf)} note={`years 1–${years}`} />
        <Row
          label="PV of terminal value"
          value={fmtMillions(bridge.pv_terminal_value)}
          note={bridge.terminal_value_share !== null ? `${fmtRate(bridge.terminal_value_share, 0)} of EV` : undefined}
        />
        <Row label="Enterprise value" value={fmtMillions(bridge.enterprise_value)} strong />
        <Row label="Less: total debt" value={fmtMillions(-bridge.total_debt)} />
        <Row label="Plus: cash" value={fmtMillions(bridge.cash)} />
        <Row label="Equity value" value={fmtMillions(bridge.equity_value)} strong />
        <Row label="÷ Shares outstanding (M)" value={fmtMillions(bridge.shares_outstanding)} />
        <Row label="Value per share" value={fmtPerShare(bridge.value_per_share, currency)} strong />
      </section>

      <section>
        <div className="label mb-1">Discount rate (WACC)</div>
        <Row label="Cost of equity" value={fmtRate(wacc.cost_of_equity, 2)} note="risk-free + beta × ERP" />
        <Row label="After-tax cost of debt" value={fmtRate(wacc.after_tax_cost_of_debt, 2)} note="pre-tax × (1 − tax)" />
        <Row label="Equity / debt weights" value={`${fmtRate(wacc.equity_weight, 0)} / ${fmtRate(wacc.debt_weight, 0)}`} />
        <Row label="WACC" value={fmtRate(wacc.wacc, 2)} strong />
      </section>

      <section>
        <div className="label mb-1">Terminal value</div>
        <Row label="Perpetuity growth" value={fmtRate(terminal.growth_rate, 2)} />
        <Row label={`Terminal value (end of year ${years})`} value={fmtMillions(terminal.value)} />
        {terminal.implied_exit_multiple !== null && (
          <Row label="Implied EV/EBITDA exit multiple" value={`${terminal.implied_exit_multiple.toFixed(1)}x`} />
        )}
        {terminal.exit_multiple !== null && terminal.exit_multiple_implied_growth !== null && (
          <Row
            label={`Growth implied by ${terminal.exit_multiple.toFixed(1)}x exit`}
            value={fmtRate(terminal.exit_multiple_implied_growth, 2)}
          />
        )}
      </section>
    </div>
  );
}
