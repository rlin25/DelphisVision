// @vitest-environment jsdom
// DV-065 Done when: ACCEPTANCE.md Script A steps 2 to 7, against a mocked API and the real store.
// Step 5 (evidence) is the evidence panel's job (DV-063); here the chat's part of it is the jump
// that selects the approved version, which every panel follows.
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import seedJson from "../../fixtures/graph.seed.json";
import seedFile from "../../../seed/seed.json";
import {
  ApiError,
  type GraphSnapshot,
  type MessageAccepted,
  type ReviewResult,
  type SessionInfo,
} from "../../lib/api/client";
import { configureHealth, resetHealth } from "../health";
import { graphStore, type EventType, type GraphEvent, type PayloadByType } from "../../lib/store";
import { ChatPanel } from "./ChatPanel";
import type { ChatApi } from "./useChat";

const seed = seedJson as GraphSnapshot;
const PROMPTS = seedFile.suggested_prompts.map((p) => p.text);
const LAUNCH = "Actually, let's push the launch back a month";
const NOW = Date.parse("2026-12-02T12:00:00Z");
const TTL_MS = 600_000; // config.yaml review.ghost_ttl_seconds

let counter = 0;
function emit<T extends EventType>(type: T, payload: PayloadByType[T], extra: Partial<GraphEvent> = {}) {
  counter += 1;
  const event = {
    event_id: `${counter}-0`,
    sandbox_id: "sb-1",
    type,
    version_counter: counter,
    origin: "external",
    transaction_id: `tx-${counter}`,
    ts: new Date().toISOString(),
    payload,
    ...extra,
  } as GraphEvent;
  let outcome = "";
  act(() => void (outcome = graphStore.getState().receive(event)));
  expect(outcome).toBe("applied");
}

function ghostPayload(over: Partial<PayloadByType["ghost.proposed"]> = {}): PayloadByType["ghost.proposed"] {
  return {
    ghost_id: "G-1",
    kind: "revision",
    target_decision_id: "D-004",
    base_version: 3,
    message_id: "m-1",
    proposed_text: "Public launch moves to April 21.",
    confidence: 0.86,
    competing_with: [],
    expires_at: new Date(Date.now() + TTL_MS).toISOString(),
    ...over,
  };
}

function mockApi() {
  let n = 0;
  const api = {
    startSession: vi.fn(
      async (): Promise<SessionInfo> => ({
        usage: { used_usd: 0, limit_usd: 0.15, state: "ok" },
        suggested_prompts: PROMPTS,
        demo_state: "live",
      }),
    ),
    postMessage: vi.fn(async (_text: string, _tx: string): Promise<MessageAccepted | null> => ({ message_id: `m-${++n}`, status: "queued" })),
    retryMessage: vi.fn(async () => undefined),
    postReview: vi.fn(
      async (ghostId: string): Promise<ReviewResult> => ({ ghost_id: ghostId, result: "rejected" }),
    ),
  } satisfies ChatApi;
  return api;
}

/** Lets pending promises and timers up to `ms` run. */
const advance = (ms = 0) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));

const transcript = () => document.querySelector("ol")!;
const lastReply = () => {
  const replies = transcript().querySelectorAll('[role="status"]');
  return replies[replies.length - 1]?.textContent ?? "";
};
const card = (subject: string) => screen.getByRole("article", { name: `Pending proposal for ${subject}` });

async function renderChat(api = mockApi()) {
  render(<ChatPanel api={api} />);
  await advance();
  return api;
}

beforeEach(() => {
  vi.useFakeTimers({ now: NOW });
  counter = 0;
  // The usage meter (DV-077) re-reads GET /usage after a capacity refusal; no network in tests.
  resetHealth();
  configureHealth({
    source: {
      getHealth: async () => ({}),
      getUsage: async () => Promise.reject(new ApiError(404, { code: "not_found", message: "no session" })),
    },
  });
  graphStore.getState().reset();
  graphStore.getState().loadSnapshot(seed);
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("ChatPanel, Script A", () => {
  it("step 1: shows the six suggested prompts from POST /session once the graph is ready", async () => {
    const api = await renderChat();
    expect(api.startSession).toHaveBeenCalledTimes(1);
    const chips = within(screen.getByRole("list", { name: "Suggested prompts" })).getAllByRole("button");
    expect(chips.map((c) => c.textContent)).toEqual(PROMPTS);
  });

  it("steps 2 to 4: prompt, pending card with countdown and challenge, approve jumps to v4", async () => {
    const api = await renderChat();
    api.postReview.mockImplementation(async (ghostId: string) => ({
      ghost_id: ghostId,
      result: "applied",
      decision_id: "D-004",
      version: 4,
    }));

    // Step 2: click the suggested prompt.
    fireEvent.click(screen.getByRole("button", { name: LAUNCH }));
    await advance();
    expect(api.postMessage).toHaveBeenCalledWith(LAUNCH, expect.stringMatching(/^[0-9a-f-]{36}$/));
    expect(transcript().textContent).toContain(LAUNCH);

    // Step 3: the ghost arrives; a pending card with countdown, Approve and Reject.
    emit("ghost.proposed", ghostPayload());
    expect(lastReply()).toContain("Looks like a change to Public launch date");
    const c = card("Public launch date");
    expect(c.textContent).toContain("Proposed · v4");
    expect(c.textContent).toContain("Public launch moves to April 21.");
    expect(within(c).getByRole("timer").textContent).toBe("expires in 10:00");
    await advance(19_000);
    expect(within(c).getByRole("timer").textContent).toBe("expires in 9:41");
    expect(within(c).getByRole("timer").getAttribute("aria-label")).toBe("Expires in 9 minutes 41 seconds");
    emit("adversary.challenge", { ghost_id: "G-1", challenge: "Marketing already booked the March webinar." });
    expect(c.textContent).toContain("Marketing already booked the March webinar.");

    // Step 4: approve (a double click sends one review), the view jumps to version 4.
    graphStore.getState().select("D-001");
    const approve = within(c).getByRole("button", { name: "Approve" });
    fireEvent.click(approve);
    fireEvent.click(approve);
    expect(within(c).getByRole("button", { name: "Reject" })).toHaveProperty("disabled", true);
    await advance();
    expect(api.postReview).toHaveBeenCalledTimes(1);
    expect(api.postReview).toHaveBeenCalledWith("G-1", "approve", expect.any(String));
    expect(screen.queryByRole("article")).toBeNull();
    expect(lastReply()).toBe("✓Approved. Public launch date is now version 4.");

    emit("decision.revised", {
      decision_id: "D-004",
      version: 4,
      previous_version: 3,
      text: "Public launch moves to April 21.",
      ghost_id: "G-1",
    });
    expect(graphStore.getState().selection).toEqual({ decisionId: "D-004", version: 4 });
    expect(graphStore.getState().decisions["D-004"].current_version).toBe(4);
    // The stream's resolution of the same ghost adds no second reply.
    expect(transcript().textContent).not.toContain("was approved");
  });

  it("step 6: a typed revision finds its decision, and a new decision is labeled as one", async () => {
    const api = await renderChat();
    const box = screen.getByRole("textbox", { name: "Message" });
    fireEvent.change(box, { target: { value: "let's raise the annual discount to 30 percent" } });
    fireEvent.keyDown(box, { key: "Enter" });
    await advance();
    expect(api.postMessage).toHaveBeenLastCalledWith("let's raise the annual discount to 30 percent", expect.any(String));
    expect((box as HTMLTextAreaElement).value).toBe("");
    emit("ghost.proposed", ghostPayload({ target_decision_id: "D-020", base_version: 1, message_id: "m-1" }));
    expect(lastReply()).toContain("Looks like a change to Annual discount");
    expect(card("Annual discount").textContent).toContain("Proposed · v2");

    fireEvent.change(box, { target: { value: "We'll run a customer advisory board every quarter" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await advance();
    emit(
      "ghost.proposed",
      ghostPayload({
        ghost_id: "G-2",
        kind: "new_decision",
        target_decision_id: null,
        base_version: null,
        message_id: "m-2",
        proposed_title: "Quarterly customer advisory board",
        proposed_team: "product",
      }),
    );
    expect(lastReply()).toContain("Looks like a new decision: Quarterly customer advisory board");
    expect(card("Quarterly customer advisory board").textContent).toContain("New decision");
  });

  it("step 7: chatter changes nothing and the chat says it did not look like a decision", async () => {
    const api = await renderChat();
    const before = graphStore.getState();
    fireEvent.change(screen.getByRole("textbox", { name: "Message" }), { target: { value: "anyone want lunch?" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await advance();
    const tx = api.postMessage.mock.calls[0][1];
    // The first check finds it still processing; the next one finds it dropped.
    api.postMessage.mockResolvedValueOnce({ message_id: "m-1", status: "processing" });
    api.postMessage.mockResolvedValueOnce({ message_id: "m-1", status: "dropped" });
    await advance(8_000);
    expect(lastReply()).not.toContain("decision");
    await advance(5_000);
    expect(api.postMessage).toHaveBeenCalledTimes(3);
    for (const call of api.postMessage.mock.calls) expect(call).toEqual(["anyone want lunch?", tx]);
    expect(lastReply()).toContain("That didn't look like a decision, so nothing changed.");
    expect(screen.queryByRole("article")).toBeNull();
    const after = graphStore.getState();
    expect(after.decisions).toBe(before.decisions);
    expect(after.versions).toBe(before.versions);
    // No more checks once it settled.
    await advance(60_000);
    expect(api.postMessage).toHaveBeenCalledTimes(3);
  });
});

describe("ChatPanel, reviews and failures", () => {
  it("reject closes the card and says nothing changed", async () => {
    const api = await renderChat();
    emit("ghost.proposed", ghostPayload());
    fireEvent.click(within(card("Public launch date")).getByRole("button", { name: "Reject" }));
    await advance();
    expect(api.postReview).toHaveBeenCalledWith("G-1", "reject", expect.any(String));
    expect(screen.queryByRole("article")).toBeNull();
    expect(lastReply()).toBe("✕Rejected. Nothing changed.");
  });

  it("a 409 review result explains itself (expired)", async () => {
    const api = await renderChat();
    api.postReview.mockResolvedValueOnce({ ghost_id: "G-1", result: "expired" });
    emit("ghost.proposed", ghostPayload());
    fireEvent.click(within(card("Public launch date")).getByRole("button", { name: "Approve" }));
    await advance();
    expect(lastReply()).toContain("expired, never reviewed");
    expect(screen.queryByRole("article")).toBeNull();
  });

  it("the countdown reaches zero, the buttons lock, and the expiry event is reported", async () => {
    await renderChat();
    emit("ghost.proposed", ghostPayload({ expires_at: new Date(Date.now() + 65_000).toISOString() }));
    const c = card("Public launch date");
    await advance(10_000);
    expect(within(c).getByRole("timer").textContent).toBe("▲ expires in 0:55");
    await advance(55_000);
    expect(within(c).getByRole("timer").textContent).toBe("◌ expired");
    expect(within(c).getByRole("button", { name: "Approve" })).toHaveProperty("disabled", true);
    emit("ghost.expired", { ghost_id: "G-1", reason: "expired_never_reviewed" });
    expect(screen.queryByRole("article")).toBeNull();
    expect(lastReply()).toContain("Public launch date expired, never reviewed");
  });

  it("competing ghosts each get a card with their own buttons", async () => {
    await renderChat();
    emit("ghost.proposed", ghostPayload());
    emit("ghost.competing", ghostPayload({ ghost_id: "G-2", message_id: "m-9", competing_with: ["G-1"] }));
    const cards = screen.getAllByRole("article");
    expect(cards).toHaveLength(2);
    expect(cards[1].textContent).toContain("competing");
    for (const c of cards) expect(within(c).getAllByRole("button")).toHaveLength(2);
  });

  it("a failed message offers Retry, which re-queues it", async () => {
    const api = await renderChat();
    fireEvent.click(screen.getByRole("button", { name: LAUNCH }));
    await advance();
    emit("message.failed", { message_id: "m-1", reason: "model_error", retryable: true });
    expect(lastReply()).toContain("Couldn't process that message, try again.");
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await advance();
    expect(api.retryMessage).toHaveBeenCalledWith("m-1");
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    emit("ghost.proposed", ghostPayload());
    expect(lastReply()).toContain("Looks like a change to Public launch date");
  });

  it("at capacity, the message is refused with a friendly reply instead of an error", async () => {
    const api = await renderChat();
    api.postMessage.mockRejectedValueOnce(
      new ApiError(429, { code: "at_capacity", message: "The demo is at capacity for this session." }),
    );
    fireEvent.click(screen.getByRole("button", { name: LAUNCH }));
    await advance();
    expect(lastReply()).toContain("The demo is at capacity");
    expect(transcript().textContent).toContain("not sent");
  });

  it("with eight proposals pending, a dropped message asks to review pending items first", async () => {
    const api = await renderChat();
    for (let i = 1; i <= 8; i++) emit("ghost.proposed", ghostPayload({ ghost_id: `G-${i}`, message_id: `x-${i}` }));
    api.postMessage.mockResolvedValueOnce({ message_id: "m-9", status: "dropped" });
    fireEvent.click(screen.getByRole("button", { name: LAUNCH }));
    await advance();
    expect(lastReply()).toContain("Review pending items first");
  });

  it("an expired sandbox is resumed with POST /session and the message sent again", async () => {
    const api = await renderChat();
    api.postMessage.mockRejectedValueOnce(new ApiError(404, { code: "not_found", message: "No active session." }));
    fireEvent.click(screen.getByRole("button", { name: LAUNCH }));
    await advance();
    expect(api.startSession).toHaveBeenCalledTimes(2);
    expect(api.postMessage).toHaveBeenCalledTimes(2);
    expect(api.postMessage.mock.calls[0][1]).toBe(api.postMessage.mock.calls[1][1]);
    expect(transcript().textContent).not.toContain("not sent");
  });
});

describe("ChatPanel, Hindsight match line (DV-078)", () => {
  it("a recall-found ghost's card shows the match line; a fallback ghost's card says so", async () => {
    await renderChat();
    emit(
      "ghost.proposed",
      ghostPayload({ candidate_source: "recall", candidate_matches: [{ decision_id: "D-004", rank: 1, current_version: 3 }] }),
    );
    expect(within(card("Public launch date")).getByText("Hindsight matched D-004 · 3 versions")).toBeTruthy();
    // ghost.competing without the fields keeps what ghost.proposed said
    emit("ghost.competing", ghostPayload({ competing_with: ["G-2"] }));
    expect(within(card("Public launch date")).getByText("Hindsight matched D-004 · 3 versions")).toBeTruthy();

    emit("ghost.proposed", ghostPayload({ ghost_id: "G-3", target_decision_id: "D-008", base_version: 1, candidate_source: "all_active" }));
    const cards = screen.getAllByRole("article");
    expect(cards.some((c) => within(c).queryByText("Matched from all active decisions"))).toBe(true);
  });
});
