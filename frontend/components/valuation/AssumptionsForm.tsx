import type { Assumption, AssumptionSource } from "@/lib/types";
import { ASSUMPTION_GROUPS, FIELD_KINDS, UNIT_SUFFIX, formatAssumption } from "@/lib/valuation";

const sourceStyle: Record<AssumptionSource, string> = {
  historical: "border-accent text-accent",
  market: "border-strong text-secondary",
  default: "border-border text-muted",
  user: "border-amber text-amber",
  missing: "border-red text-red"
};

interface Props {
  assumptions: Assumption[];
  drafts: Record<string, string>;
  toggles: Record<string, boolean>;
  errors: Record<string, string>;
  disabled: boolean;
  onDraftChange: (key: string, text: string) => void;
  onToggle: (key: string, value: boolean) => void;
}

export function AssumptionsForm({ assumptions, drafts, toggles, errors, disabled, onDraftChange, onToggle }: Props) {
  const byKey = new Map(assumptions.map((assumption) => [assumption.key, assumption]));

  return (
    <div className="space-y-5">
      {ASSUMPTION_GROUPS.map((group) => (
        <section key={group.title}>
          <div className="label mb-1">{group.title}</div>
          {group.keys.map((key) => {
            const assumption = byKey.get(key);
            if (!assumption) return null;
            const kind = FIELD_KINDS[key];
            const edited = key in drafts || key in toggles;
            const source: AssumptionSource = edited ? "user" : assumption.source;
            const inputId = `assumption-${key}`;
            return (
              <div key={key} className="grid grid-cols-1 items-start gap-x-3 gap-y-1 border-b border-border py-2 sm:grid-cols-[140px_180px_minmax(0,1fr)]">
                <label htmlFor={inputId} className="pt-1 text-sm text-secondary">
                  {assumption.label}
                </label>
                <div>
                  {kind === "boolean" ? (
                    <input
                      id={inputId}
                      type="checkbox"
                      className="mt-1.5"
                      disabled={disabled}
                      checked={toggles[key] ?? Boolean(assumption.value)}
                      onChange={(event) => onToggle(key, event.target.checked)}
                    />
                  ) : (
                    <div className="flex items-center gap-1">
                      <input
                        id={inputId}
                        className={`numeric h-7 w-full border bg-transparent px-1.5 text-right text-sm ${
                          errors[key] ? "border-red" : "border-border"
                        }`}
                        disabled={disabled}
                        inputMode="decimal"
                        placeholder={assumption.source === "missing" ? "Required" : ""}
                        value={drafts[key] ?? formatAssumption(key, assumption.value)}
                        onChange={(event) => onDraftChange(key, event.target.value)}
                        aria-invalid={Boolean(errors[key])}
                        aria-describedby={`${inputId}-note`}
                      />
                      <span className="w-5 shrink-0 text-xs text-muted">{UNIT_SUFFIX[kind]}</span>
                    </div>
                  )}
                  {errors[key] && <div className="mt-1 text-xs text-red">{errors[key]}</div>}
                </div>
                <div id={`${inputId}-note`} className="text-xs leading-5 text-muted">
                  <span className={`mr-2 inline-block border px-1 text-[10px] uppercase tracking-[0.06em] ${sourceStyle[source]}`}>
                    {source}
                  </span>
                  {edited ? "Edited. Run the valuation to apply." : assumption.note}
                </div>
              </div>
            );
          })}
        </section>
      ))}
    </div>
  );
}
