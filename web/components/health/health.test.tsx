// @vitest-environment jsdom
// DV-075 Done when: the panel shows queue depth, latency, memory layer and the meter. Against a
// mocked GET /health and /usage and the real graph store (usage.updated, system.degraded).
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import seedJson from "../../fixtures/graph.seed.json";
import { ApiError, type GraphSnapshot, type Health, type Usage } from "../../lib/api/client";
import { graphStore, type GraphEvent } from "../../lib/store";
import { configureHealth, DegradedBadge, HealthPanel, HealthToggle, resetHealth, RestingBanner } from ".";

const seed = seedJson as GraphSnapshot;
let counter = 0;

function send(type: "usage.updated" | "system.degraded", payload: Record<string, unknown>) {
  counter += 1;
  act(() => {
    graphStore.getState().receive({
      event_id: `${counter}-0`,
      sandbox_id: "s-1",
      type,
      version_counter: counter,
      origin: "system",
      transaction_id: "00000000-0000-0000-0000-000000000001",
      ts: "2026-12-02T11:00:00Z",
      payload,
    } as unknown as GraphEvent);
  });
}

function mockApi(health: Health | (() => Health), usage: Usage | null = null, intervalMs = 40) {
  const getHealth = vi.fn(async () => (typeof health === "function" ? health() : health));
  const getUsage = vi.fn(async () => {
    if (!usage) throw new ApiError(404, { code: "not_found", message: "no session" });
    return usage;
  });
  configureHealth({ source: { getHealth, getUsage }, intervalMs });
  return { getHealth, getUsage };
}

const HEALTHY: Health = {
  demo_state: "live",
  queue_depth: 3,
  p95_latency_ms: 1500,
  memory_layer: "ok",
  model_provider: "ok",
  reconciliation_flags: 0,
  hindsight_calls: 42,
  recall_p95_ms: 180,
};

const row = (id: string) => screen.getByTestId(id);
const value = (id: string) => row(id).querySelector("dd")?.textContent;
const levelOf = (id: string) => row(id).querySelector<HTMLElement>("[data-level]")?.dataset.level;

beforeEach(() => {
  counter = 0;
  resetHealth();
  graphStore.getState().reset();
  act(() => void graphStore.getState().loadSnapshot(seed));
});

afterEach(() => {
  cleanup();
  resetHealth();
  configureHealth();
});

describe("HealthPanel", () => {
  it("shows queue depth, latency, memory layer, model provider, Hindsight and the meter", async () => {
    mockApi({ ...HEALTHY, memory_layer: "slow" });
    render(<HealthPanel />);
    await waitFor(() => expect(row("health-queue").textContent).toContain("3"));
    expect(row("health-latency").textContent).toContain("1.5 s");
    expect(levelOf("health-memory-layer")).toBe("slow");
    expect(row("health-memory-layer").textContent).toContain("slow");
    expect(levelOf("health-model-provider")).toBe("ok");
    expect(value("health-hindsight")).toBe("42 calls this hour · recall p95 180 ms");

    send("usage.updated", { used: 0.06, limit: 0.15, state: "ok" });
    const meter = screen.getByRole("meter", { name: "Session usage" });
    expect(meter.getAttribute("aria-valuenow")).toBe("40");
    expect(row("health-usage").textContent).toContain("$0.060 of $0.150");
    send("usage.updated", { used: 0.13, limit: 0.15, state: "near_cap" });
    expect(row("health-usage").dataset.state).toBe("near_cap");
  });

  it("polls GET /health on an interval and keeps the latest answer", async () => {
    let depth = 0;
    const { getHealth } = mockApi(() => ({ ...HEALTHY, queue_depth: depth++ }));
    render(<HealthPanel />);
    await waitFor(() => expect(getHealth.mock.calls.length).toBeGreaterThanOrEqual(3));
    await waitFor(() => expect(Number(value("health-queue"))).toBeGreaterThanOrEqual(2));
  });

  it("stops polling when the last health component unmounts", async () => {
    const { getHealth } = mockApi(HEALTHY);
    const { unmount } = render(
      <>
        <HealthPanel />
        <DegradedBadge />
      </>,
    );
    await waitFor(() => expect(getHealth).toHaveBeenCalled());
    expect(getHealth).toHaveBeenCalledTimes(1); // one shared poll for both components
    unmount();
    const calls = getHealth.mock.calls.length;
    await new Promise((r) => setTimeout(r, 120));
    expect(getHealth.mock.calls.length).toBe(calls);
  });

  it("uses GET /usage until the stream sends usage.updated", async () => {
    mockApi(HEALTHY, { used_usd: 0.03, limit_usd: 0.15, state: "ok", messages_remaining_estimate: 9 });
    render(<HealthPanel />);
    await waitFor(() => expect(row("health-usage").textContent).toContain("about 9 messages left"));
  });

  it("says so when the API does not answer", async () => {
    configureHealth({
      source: { getHealth: async () => Promise.reject(new TypeError("fetch failed")), getUsage: async () => Promise.reject(new TypeError("x")) },
      intervalMs: 1000,
    });
    render(<HealthPanel />);
    await screen.findByText("The API did not answer the last check.");
    expect(levelOf("health-memory-layer")).toBe("unknown");
  });
});

describe("DegradedBadge", () => {
  it("is hidden while everything is ok and names a degraded component", async () => {
    mockApi(HEALTHY, null, 60_000);
    render(<DegradedBadge />);
    await act(async () => new Promise((r) => setTimeout(r, 10)));
    expect(screen.queryByTestId("degraded-badge")).toBeNull();

    // system.degraded, newer than the last poll, wins until the next poll says otherwise
    send("system.degraded", { component: "memory_layer", state: "slow" });
    expect(screen.getByTestId("degraded-badge").textContent).toBe("Memory layer is slow");
    send("system.degraded", { component: "model_provider", state: "down" });
    const badge = screen.getByTestId("degraded-badge");
    expect(badge.textContent).toBe("Model provider is down (+1)");
    expect(badge.dataset.level).toBe("down");
    send("system.degraded", { component: "memory_layer", state: "ok" });
    send("system.degraded", { component: "model_provider", state: "ok" });
    expect(screen.queryByTestId("degraded-badge")).toBeNull();
  });

  it("follows the poll once it is newer than the stream", async () => {
    let health: Health = HEALTHY;
    const { getHealth } = mockApi(() => health);
    render(<DegradedBadge />);
    await waitFor(() => expect(getHealth).toHaveBeenCalled());
    await act(async () => new Promise((r) => setTimeout(r, 5)));
    send("system.degraded", { component: "memory_layer", state: "down" });
    expect(screen.getByTestId("degraded-badge")).toBeTruthy();
    await waitFor(() => expect(screen.queryByTestId("degraded-badge")).toBeNull());
    health = { ...HEALTHY, model_provider: "slow" };
    expect((await screen.findByTestId("degraded-badge")).textContent).toBe("Model provider is slow");
  });
});

describe("HealthToggle", () => {
  it("opens the panel from the toggle and from the badge", async () => {
    mockApi({ ...HEALTHY, memory_layer: "down" });
    render(<HealthToggle />);
    expect(screen.queryByTestId("health-panel")).toBeNull();
    fireEvent.click(await screen.findByTestId("degraded-badge"));
    expect(screen.getByTestId("health-panel")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Hide system health" }));
    expect(screen.queryByTestId("health-panel")).toBeNull();
  });
});

describe("Synthetic check and resting state (DV-076, drill C8)", () => {
  it("shows the last synthetic check in the panel", async () => {
    mockApi({ ...HEALTHY, last_synthetic_ok: false, last_synthetic_check: new Date().toISOString() });
    render(<HealthPanel />);
    await waitFor(() => expect(levelOf("health-synthetic")).toBe("down"));
    expect(row("health-synthetic").textContent).toContain("just now");
  });

  it("says not run yet before the first check", async () => {
    mockApi(HEALTHY);
    render(<HealthPanel />);
    await waitFor(() => expect(row("health-queue").textContent).toContain("3"));
    expect(value("health-synthetic")).toBe("not run yet");
  });

  it("switches the page to 'demo is resting' and back after a pass, on its own", async () => {
    let state: Health = { ...HEALTHY, last_synthetic_ok: false, demo_state: "resting" };
    mockApi(() => state);
    render(<RestingBanner />);
    await waitFor(() => expect(screen.getByTestId("resting-banner").textContent).toContain("The demo is resting."));
    state = { ...HEALTHY, last_synthetic_ok: true };
    await waitFor(() => expect(screen.queryByTestId("resting-banner")).toBeNull());
  });
});
