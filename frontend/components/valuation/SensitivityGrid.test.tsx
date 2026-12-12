import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { SensitivityGrid } from "@/components/valuation/SensitivityGrid";

afterEach(cleanup);

describe("SensitivityGrid", () => {
  it("highlights the base case even though the API rounds grid values but not the base WACC", () => {
    render(
      <SensitivityGrid
        baseWacc={0.0696258}
        baseGrowth={0.025}
        sensitivity={{
          wacc_values: [0.064626, 0.069626, 0.074626],
          growth_values: [0.0225, 0.025, 0.0275],
          value_per_share: [
            [227.7, 243.03, null],
            [197.42, 209.36, 222.71],
            [172.95, 182.48, 193.02]
          ]
        }}
      />
    );

    expect(screen.getByText("209.36").className).toContain("border-accent");
    expect(screen.getByText("243.03").className).not.toContain("border-accent");
    expect(screen.getByText("6.96%").className).toContain("text-primary");
    expect(screen.getByText("n/a").getAttribute("title")).toBe("WACC must exceed terminal growth");
  });
});
