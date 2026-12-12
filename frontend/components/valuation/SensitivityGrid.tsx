import type { DCFResult } from "@/lib/types";
import { fmtRate } from "@/lib/valuation";

interface Props {
  sensitivity: DCFResult["sensitivity"];
  baseWacc: number;
  baseGrowth: number;
}

// The API rounds grid values to 6 decimal places but returns the base WACC unrounded, so compare loosely.
const near = (a: number, b: number) => Math.abs(a - b) < 1e-6;

export function SensitivityGrid({ sensitivity, baseWacc, baseGrowth }: Props) {
  return (
    <section>
      <div className="label mb-1">Value per share sensitivity</div>
      <div className="overflow-x-auto">
        <table className="numeric text-sm">
          <thead>
            <tr className="text-xs text-muted">
              <th className="px-2 py-1 text-left font-normal">WACC ↓ / growth →</th>
              {sensitivity.growth_values.map((growth) => (
                <th key={growth} className={`px-3 py-1 text-right font-normal ${near(growth, baseGrowth) ? "text-primary" : ""}`}>
                  {fmtRate(growth, 2)}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {sensitivity.wacc_values.map((wacc, rowIndex) => (
              <tr key={wacc} className="border-t border-border">
                <th className={`px-2 py-1 text-left text-xs font-normal ${near(wacc, baseWacc) ? "text-primary" : "text-muted"}`}>
                  {fmtRate(wacc, 2)}
                </th>
                {sensitivity.value_per_share[rowIndex].map((value, columnIndex) => {
                  const isBase = near(wacc, baseWacc) && near(sensitivity.growth_values[columnIndex], baseGrowth);
                  return (
                    <td
                      key={sensitivity.growth_values[columnIndex]}
                      className={`px-3 py-1 text-right ${isBase ? "border border-accent bg-accent/15 font-medium text-primary" : "text-secondary"}`}
                      title={value === null ? "WACC must exceed terminal growth" : undefined}
                    >
                      {value === null ? "n/a" : value.toFixed(2)}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="mt-1 text-xs text-muted">The outlined cell is the base case. Each step changes one input; the rest stay fixed.</div>
    </section>
  );
}
