import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { IntradayAlerts } from "@/components/triage/IntradayAlerts";
import { getIntradayAlerts } from "@/lib/api";

vi.mock("@/lib/api", () => ({ getIntradayAlerts: vi.fn() }));
const mockedAlerts = vi.mocked(getIntradayAlerts);

// Braces matter: a function returned from beforeEach runs as cleanup, and mockReset() returns the mock.
beforeEach(() => {
  mockedAlerts.mockReset();
});
afterEach(cleanup);

describe("IntradayAlerts", () => {
  it("stays hidden when streaming is off", async () => {
    mockedAlerts.mockResolvedValue({ streaming_enabled: false, alerts: [] });
    const { container } = render(<IntradayAlerts />);

    await waitFor(() => expect(mockedAlerts).toHaveBeenCalled());
    expect(container.innerHTML).toBe("");
  });

  it("lists alerts with the reason behind each one", async () => {
    mockedAlerts.mockResolvedValue({
      streaming_enabled: true,
      alerts: [
        {
          alert_id: "MSFT:2026-12-11T15:25:00Z:volume_spike",
          ticker: "MSFT",
          minute: "2026-12-11T15:25:00Z",
          code: "volume_spike",
          label: "Intraday volume spike",
          detail: "Volume of 5,000 is 5.0x the average of the previous 25 minutes.",
          impact: 2
        }
      ]
    });

    render(<IntradayAlerts />);

    expect(await screen.findByText("Intraday volume spike")).toBeTruthy();
    expect(screen.getByText(/5\.0x the average of the previous 25 minutes/)).toBeTruthy();
    expect(screen.getByText("MSFT").getAttribute("href")).toBe("/research/MSFT");
  });

  it("shows an error when the first request fails instead of hiding the section", async () => {
    mockedAlerts.mockImplementation(async () => {
      throw new Error("Backend unavailable");
    });

    render(<IntradayAlerts />);

    expect((await screen.findByRole("alert")).textContent).toBe("Intraday alerts unavailable: Backend unavailable");
  });

  it("says so when streaming is on but nothing has triggered", async () => {
    mockedAlerts.mockResolvedValue({ streaming_enabled: true, alerts: [] });

    render(<IntradayAlerts />);

    expect(await screen.findByText("No intraday alerts in the last 24 hours.")).toBeTruthy();
  });
});
