// @vitest-environment jsdom
// DV-077 Done when: visual review of ACCEPTANCE.md Script A step 8. These tests pin each state the
// review looks at: the header meter at zero, moving, near the cap (warning), at capacity for the
// session and for the whole demo (friendly message, paused message box), never an error.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import seedJson from "../../fixtures/graph.seed.json";
import { ApiError, type GraphSnapshot, type SessionInfo, type Usage } from "../../lib/api/client";
import { graphStore, type GraphEvent, type UsagePayload } from "../../lib/store";
import { ChatPanel } from "../chat/ChatPanel";
import type { ChatApi } from "../chat/useChat";
import { AppHeader } from "../shell/AppHeader";
import {
  configureHealth,
  healthStore,
  HeaderUsageMeter,
  meterDetail,
  noteCapacityRefusal,
  reopensIn,
  resetHealth,
  visitorUsage,
} from ".";

const seed = seedJson as GraphSnapshot;
const NOW = Date.parse("2026-12-02T12:00:00Z");
let counter = 0;

function sendUsage(payload: UsagePayload) {
  counter += 1;
  act(() => {
    graphStore.getState().receive({
      event_id: `${counter}-0`,
      sandbox_id: "s-1",
      type: "usage.updated",
      version_counter: counter,
      origin: "system",
      transaction_id: "00000000-0000-0000-0000-000000000001",
      ts: "2026-12-02T11:00:00Z",
      payload,
    } as unknown as GraphEvent);
  });
}

function mockUsage(usage: Usage | null) {
  const getUsage = vi.fn(async () => {
    if (!usage) throw new ApiError(404, { code: "not_found", message: "no session" });
    return usage;
  });
  configureHealth({ source: { getHealth: async () => ({}), getUsage } });
  return getUsage;
}

function chatApi(usage: Usage = { used_usd: 0, limit_usd: 0.15, state: "ok" }) {
  return {
    startSession: vi.fn(async (): Promise<SessionInfo> => ({ usage, suggested_prompts: ["Push the launch"], demo_state: "live" })),
    postMessage: vi.fn(async () => ({ message_id: "m-1", status: "queued" as const })),
    retryMessage: vi.fn(async () => undefined),
    postReview: vi.fn(async (ghostId: string) => ({ ghost_id: ghostId, result: "rejected" as const })),
  } satisfies ChatApi;
}

const meter = () => screen.getByTestId("usage-meter");
const notice = () => screen.queryByTestId("capacity-notice");
const box = () => screen.getByRole("textbox", { name: "Message" });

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
  vi.useRealTimers();
});

describe("visitorUsage", () => {
  const polled: Usage = { used_usd: 0.03, limit_usd: 0.15, state: "ok", messages_remaining_estimate: 9, global_state: "ok" };

  it("prefers the newer reading: spend only grows", () => {
    expect(visitorUsage({ used: 0.06, limit: 0.15, state: "ok" }, polled, null).usage?.used_usd).toBe(0.06);
    expect(visitorUsage({ used: 0.03, limit: 0.15, state: "ok" }, polled, null).usage).toEqual(polled);
  });

  it("near the cap is a warning, not a capacity state", () => {
    const v = visitorUsage({ used: 0.13, limit: 0.15, state: "near_cap" }, null, null);
    expect(v).toMatchObject({ state: "near_cap", capScope: null });
  });

  it("at capacity names its scope: the session or the whole demo", () => {
    expect(visitorUsage({ used: 0.15, limit: 0.15, state: "at_capacity" }, null, null)).toMatchObject({
      state: "at_capacity",
      capScope: "session",
    });
    expect(visitorUsage(null, { ...polled, global_state: "at_capacity" }, null)).toMatchObject({
      state: "at_capacity",
      capScope: "global",
    });
  });

  it("a 429 refusal caps at once, and a global one lapses when the cap reopens", () => {
    const later = NOW + 3_600_000;
    const refusal = { scope: "global" as const, reopensAt: later };
    expect(visitorUsage(null, polled, refusal, NOW)).toMatchObject({ state: "at_capacity", reopensAt: later });
    expect(visitorUsage(null, polled, refusal, later + 1)).toMatchObject({ state: "ok", capScope: null });
  });

  it("reopensIn words the wait", () => {
    expect(reopensIn(NOW + 5 * 3_600_000, NOW)).toBe("in about 5 h");
    expect(reopensIn(NOW + 20 * 60_000, NOW)).toBe("in about 20 min");
    expect(reopensIn(null, NOW)).toBe("tomorrow");
  });
});

describe("noteCapacityRefusal", () => {
  it("records only 429 at_capacity: with a wait it is the global cap, without one the session", () => {
    mockUsage(null);
    expect(noteCapacityRefusal(new ApiError(429, { code: "rate_limited", message: "slow" }))).toBe(false);
    expect(healthStore.getState().capacity).toBeNull();
    expect(noteCapacityRefusal(new ApiError(429, { code: "at_capacity", message: "x" }))).toBe(true);
    expect(healthStore.getState().capacity).toEqual({ scope: "session", reopensAt: null });
    noteCapacityRefusal(new ApiError(429, { code: "at_capacity", message: "x", retry_after_seconds: 60 }), NOW);
    expect(healthStore.getState().capacity).toEqual({ scope: "global", reopensAt: NOW + 60_000 });
  });
});

describe("HeaderUsageMeter", () => {
  it("sits in the header's usage-meter slot and starts at zero", async () => {
    const getUsage = mockUsage({ used_usd: 0, limit_usd: 0.15, state: "ok", fraction_used: 0 });
    const { container } = render(<AppHeader usageMeter={<HeaderUsageMeter />} />);
    await waitFor(() => expect(getUsage).toHaveBeenCalled());
    const slot = container.querySelector('[data-slot="usage-meter"]')!;
    const bar = within(slot as HTMLElement).getByRole("meter", { name: "Session usage" });
    expect(bar.getAttribute("aria-valuenow")).toBe("0");
    expect(meter().dataset.state).toBe("ok");
    expect(meter().textContent).toContain("0%");
    expect(screen.queryByTestId("usage-meter-state")).toBeNull();
  });

  it("shows zero before any session exists", async () => {
    mockUsage(null);
    render(<HeaderUsageMeter />);
    expect(screen.getByRole("meter").getAttribute("aria-valuenow")).toBe("0");
    expect(meter().title).toContain("nothing spent yet");
  });

  it("moves with usage.updated", () => {
    mockUsage(null);
    render(<HeaderUsageMeter />);
    sendUsage({ used: 0.06, limit: 0.15, state: "ok" });
    expect(screen.getByRole("meter").getAttribute("aria-valuenow")).toBe("40");
    expect(meter().textContent).toContain("40%");
    expect(meter().title).toBe("Usage: $0.060 of $0.150 this visit.");
  });

  it("warns near the cap with a shape cue and re-reads the messages-left estimate", async () => {
    const getUsage = mockUsage({ used_usd: 0.13, limit_usd: 0.15, state: "near_cap", messages_remaining_estimate: 2 });
    render(<HeaderUsageMeter />);
    sendUsage({ used: 0.12, limit: 0.15, state: "near_cap" });
    expect(meter().dataset.state).toBe("near_cap");
    expect(screen.getByTestId("usage-meter-state").textContent).toBe("▲ near the cap");
    await waitFor(() => expect(meter().title).toContain("about 2 messages left"));
    expect(getUsage.mock.calls.length).toBeGreaterThanOrEqual(2);
  });

  it("at capacity for the session: full bar, ■ at capacity", () => {
    mockUsage(null);
    render(<HeaderUsageMeter />);
    sendUsage({ used: 0.15, limit: 0.15, state: "at_capacity" });
    expect(meter().dataset.state).toBe("at_capacity");
    expect(screen.getByTestId("usage-meter-state").textContent).toBe("■ at capacity");
    expect(meterDetail({ usage: null, state: "at_capacity", capScope: "session", reopensAt: null })).toContain(
      "nothing spent yet",
    );
  });

  it("at capacity for the whole demo: says so even when this visit has budget left", async () => {
    mockUsage({ used_usd: 0.02, limit_usd: 0.15, state: "ok", global_state: "at_capacity" });
    render(<HeaderUsageMeter />);
    await waitFor(() => expect(meter().dataset.state).toBe("at_capacity"));
    expect(screen.getByTestId("usage-meter-state").textContent).toBe("■ demo at capacity");
    expect(meter().title).toContain("the demo is at capacity for today");
  });
});

describe("ChatPanel capacity states", () => {
  it("ok: no notice, the message box is open", async () => {
    mockUsage(null);
    render(<ChatPanel api={chatApi()} suggestedPrompts={["Push the launch"]} />);
    expect(notice()).toBeNull();
    expect((box() as HTMLTextAreaElement).disabled).toBe(false);
  });

  it("near the cap: a warning with the messages left, still open", async () => {
    mockUsage({ used_usd: 0.13, limit_usd: 0.15, state: "near_cap", messages_remaining_estimate: 1 });
    render(<ChatPanel api={chatApi()} suggestedPrompts={["Push the launch"]} />);
    sendUsage({ used: 0.12, limit: 0.15, state: "near_cap" });
    await waitFor(() => expect(notice()?.textContent).toContain("about 1 message left"));
    expect(notice()?.dataset.state).toBe("near_cap");
    expect((box() as HTMLTextAreaElement).disabled).toBe(false);
  });

  it("at capacity (session): a friendly notice, the box and chips paused, reviewing still allowed", async () => {
    mockUsage(null);
    render(<ChatPanel api={chatApi()} suggestedPrompts={["Push the launch"]} />);
    sendUsage({ used: 0.15, limit: 0.15, state: "at_capacity" });
    expect(notice()?.dataset.state).toBe("at_capacity");
    expect(notice()?.textContent).toContain("The demo is at capacity");
    expect(notice()?.textContent).toContain("You can still explore the graph and review pending proposals.");
    expect((box() as HTMLTextAreaElement).disabled).toBe(true);
    expect((box() as HTMLTextAreaElement).placeholder).toContain("paused");
    expect((screen.getByRole("button", { name: "Push the launch" }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: "Send" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("a 429 at_capacity on send switches the meter and the box to the global capacity state", async () => {
    vi.useFakeTimers({ now: NOW });
    mockUsage({ used_usd: 0.02, limit_usd: 0.15, state: "ok", global_state: "at_capacity" });
    const api = chatApi();
    api.postMessage.mockRejectedValueOnce(
      new ApiError(429, { code: "at_capacity", message: "The demo is at capacity for today.", retry_after_seconds: 5 * 3600 }),
    );
    render(
      <>
        <HeaderUsageMeter />
        <ChatPanel api={api} suggestedPrompts={["Push the launch"]} />
      </>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Push the launch" }));
    await act(async () => void (await vi.advanceTimersByTimeAsync(0)));
    expect(notice()?.textContent).toContain("for today, so new messages are paused. They open again in about 5 h.");
    expect(meter().dataset.state).toBe("at_capacity");
    expect(screen.getByTestId("usage-meter-state").textContent).toBe("■ demo at capacity");
    expect((box() as HTMLTextAreaElement).disabled).toBe(true);
    // The refusal itself reads as a warning reply, not an error.
    const replies = document.querySelectorAll<HTMLElement>('ol [role="status"]');
    expect(replies[replies.length - 1]?.dataset.tone).toBe("warning");
  });

  it("POST /session's usage fills the meter before any event", async () => {
    vi.useFakeTimers({ now: NOW });
    mockUsage(null);
    render(
      <>
        <HeaderUsageMeter />
        <ChatPanel api={chatApi({ used_usd: 0.09, limit_usd: 0.15, state: "ok" })} />
      </>,
    );
    await act(async () => void (await vi.advanceTimersByTimeAsync(3_000)));
    expect(meter().textContent).toContain("60%");
  });
});
