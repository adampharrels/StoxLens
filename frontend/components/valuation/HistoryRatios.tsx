import type { HistoricalYear } from "@/lib/types";
import { fmtMillions, fmtRate } from "@/lib/valuation";

const rows: Array<{ label: string; value: (year: HistoricalYear) => string }> = [
  { label: "Revenue (M)", value: (year) => fmtMillions(year.revenue) },
  { label: "Revenue growth", value: (year) => fmtRate(year.revenue_growth) },
  { label: "Operating margin", value: (year) => fmtRate(year.operating_margin) },
  { label: "Effective tax rate", value: (year) => fmtRate(year.effective_tax_rate) },
  { label: "D&A / revenue", value: (year) => fmtRate(year.da_pct_revenue) },
  { label: "Capex / revenue", value: (year) => fmtRate(year.capex_pct_revenue) },
  { label: "NWC / revenue", value: (year) => fmtRate(year.nwc_pct_revenue) }
];

export function HistoryRatios({ history, source }: { history: HistoricalYear[]; source: string | null }) {
  if (history.length === 0) return null;
  // Oldest on the left, newest on the right, as in a model's historical columns.
  const years = [...history].reverse();

  return (
    <section>
      <div className="label mb-1">Historical ratios behind the defaults</div>
      <div className="overflow-x-auto">
        <table className="numeric w-full min-w-[480px] text-sm">
          <thead>
            <tr className="border-b border-border text-xs text-muted">
              <th className="py-1.5 text-left font-normal" />
              {years.map((year) => (
                <th key={year.fiscal_year_end} className="py-1.5 text-right font-normal">
                  FY{year.fiscal_year_end.slice(0, 4)}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr key={row.label} className="border-b border-border">
                <td className="py-1.5 pr-4 text-secondary">{row.label}</td>
                {years.map((year) => (
                  <td key={year.fiscal_year_end} className="py-1.5 text-right">
                    {row.value(year)}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="mt-1 text-xs text-muted">
        Source: {source ?? "provider"} annual reports. Growth for the earliest year needs the year before it, so it shows as –.
      </div>
    </section>
  );
}
