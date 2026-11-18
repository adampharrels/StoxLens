import type { DCFProjectionYear } from "@/lib/types";
import { fmtMillions, fmtRate } from "@/lib/valuation";

type RowSpec = {
  label: string;
  value: (year: DCFProjectionYear) => string;
  strong?: boolean;
  muted?: boolean;
};

const rows: RowSpec[] = [
  { label: "Revenue", value: (year) => fmtMillions(year.revenue), strong: true },
  { label: "Growth", value: (year) => fmtRate(year.revenue_growth), muted: true },
  { label: "EBIT", value: (year) => fmtMillions(year.ebit) },
  { label: "Margin", value: (year) => fmtRate(year.ebit_margin), muted: true },
  { label: "Less: taxes on EBIT", value: (year) => fmtMillions(-year.taxes) },
  { label: "NOPAT", value: (year) => fmtMillions(year.nopat) },
  { label: "Plus: D&A", value: (year) => fmtMillions(year.da) },
  { label: "Less: capex", value: (year) => fmtMillions(-year.capex) },
  { label: "Less: increase in NWC", value: (year) => fmtMillions(-year.change_in_nwc) },
  { label: "Unlevered free cash flow", value: (year) => fmtMillions(year.ufcf), strong: true },
  { label: "Discount factor", value: (year) => year.discount_factor.toFixed(3), muted: true },
  { label: "PV of free cash flow", value: (year) => fmtMillions(year.pv_ufcf), strong: true }
];

export function ProjectionTable({ projection, currency }: { projection: DCFProjectionYear[]; currency: string }) {
  return (
    <section>
      <div className="label mb-1">Projection ({currency || "currency"} M)</div>
      <div className="overflow-x-auto">
        <table className="numeric w-full min-w-[560px] text-sm">
          <thead>
            <tr className="border-b border-border text-xs text-muted">
              <th className="py-1.5 text-left font-normal" />
              {projection.map((year) => (
                <th key={year.year} className="py-1.5 text-right font-normal">
                  Year {year.year}
                  <div className="text-[10px]">t = {year.discount_period}</div>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr key={row.label} className={`border-b border-border ${row.strong ? "font-medium" : ""}`}>
                <td className={`py-1.5 pr-4 text-left ${row.muted ? "pl-3 text-xs text-muted" : "text-secondary"}`}>{row.label}</td>
                {projection.map((year) => (
                  <td key={year.year} className={`py-1.5 text-right ${row.muted ? "text-xs text-muted" : ""}`}>
                    {row.value(year)}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
