import { type Range, fmtPerShare } from "@/lib/valuation";

interface Bar {
  label: string;
  range: Range;
  marker?: number;
}

interface Props {
  bars: Bar[];
  lastPrice: number | null;
  currency: string;
}

// A "football field" lines up value ranges from different methods on one axis, so the reader can see
// where they overlap and where the market price sits.
export function FootballField({ bars, lastPrice, currency }: Props) {
  if (bars.length === 0) return null;
  const points = bars.flatMap((bar) => [bar.range.low, bar.range.high]).concat(lastPrice ?? []);
  const min = Math.min(...points);
  const max = Math.max(...points);
  const padding = (max - min) * 0.08 || 1;
  const axisLow = Math.max(0, min - padding);
  const axisHigh = max + padding;
  const position = (value: number) => `${((value - axisLow) / (axisHigh - axisLow)) * 100}%`;

  return (
    <section>
      <div className="label mb-2">Valuation range</div>
      <div className="space-y-3">
        {bars.map((bar) => (
          <div key={bar.label} className="grid grid-cols-1 items-center gap-x-3 gap-y-1 sm:grid-cols-[170px_minmax(0,1fr)]">
            <div className="text-xs text-secondary">{bar.label}</div>
            <div className="relative h-6">
              <div
                className="absolute top-1 h-4 bg-accent/25"
                style={{ left: position(bar.range.low), width: `calc(${position(bar.range.high)} - ${position(bar.range.low)})` }}
              />
              {bar.marker !== undefined && (
                <div className="absolute top-0.5 h-5 w-0.5 bg-accent" style={{ left: position(bar.marker) }} aria-hidden />
              )}
              {lastPrice !== null && (
                <div className="absolute inset-y-0 w-0.5 bg-amber" style={{ left: position(lastPrice) }} aria-hidden />
              )}
              <div className="numeric absolute -bottom-3 text-[10px] text-muted" style={{ left: position(bar.range.low) }}>
                {bar.range.low.toFixed(0)}
              </div>
              <div
                className="numeric absolute -bottom-3 -translate-x-full text-[10px] text-muted"
                style={{ left: position(bar.range.high) }}
              >
                {bar.range.high.toFixed(0)}
              </div>
            </div>
          </div>
        ))}
      </div>
      {lastPrice !== null && (
        <div className="mt-5 text-xs text-muted">
          <span className="text-amber">Amber line</span>: last price {fmtPerShare(lastPrice, currency)}. Green tick: DCF base case.
        </div>
      )}
    </section>
  );
}
