// @vitest-environment jsdom
// The unlisted /live page (ACCEPTANCE.md Script B): the owner's Slack-fed sandbox, read-only.
// The page's wiring with only the network faked: the real API client and connector, a fake SSE.
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it } from "vitest";
import seedJson from "../../fixtures/graph.seed.json";
import { API_BASE, createApiClient, LIVE_EVENTS_URL, type GraphSnapshot } from "../../lib/api/client";
import { connectEvents, graphStore, type EventSourceLike } from "../../lib/store";
import { installReactFlowShims } from "../../test/dom";
import { metadata } from "../../app/live/page";
import { liveConnectOptions, LiveWorkspace } from "./LiveWorkspace";

const seed = seedJson as GraphSnapshot;
const SANDBOX = "11111111-1111-1111-1111-111111111111";
const GHOST_ID = "gh_0123456789ab";
const MESSAGE_ID = "33333333-3333-3333-3333-333333333333";

class FakeEventSource implements EventSourceLike {
  readyState = 0;
  onopen: EventSourceLike["onopen"] = null;
  onmessage: EventSourceLike["onmessage"] = null;
  onerror: EventSourceLike["onerror"] = null;
  constructor(readonly url: string) {}
  close() {
    this.readyState = 2;
  }
  open() {
    this.readyState = 1;
    this.onopen?.call(this, new Event("open"));
  }
  fail() {
    this.readyState = 2;
    this.onerror?.call(this, new Event("error"));
  }
  push(data: unknown) {
    act(() => void this.onmessage?.call(this, { data: JSON.stringify(data) } as MessageEvent));
  }
}

function fakeServer() {
  const calls: string[] = [];
  const json = (status: number, body: unknown) =>
    new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
  const fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).slice(API_BASE.length);
    calls.push(`${init?.method ?? "GET"} ${path}`);
    if (path === "/live/graph") return json(200, { ...seed, last_event_id: "10-0" });
    if (path.startsWith("/live/decisions/")) return json(404, { code: "not_found", message: "not in this test" });
    return json(404, { code: "not_found", message: `no route ${path}` });
  };
  return { calls, fetch: fetch as typeof globalThis.fetch };
}

let seq = 10;
function envelope(type: string, payload: Record<string, unknown>) {
  seq += 1;
  return {
    event_id: `${seq}-0`,
    sandbox_id: SANDBOX,
    type,
    version_counter: seq,
    origin: "external",
    transaction_id: "22222222-2222-2222-2222-222222222222",
    ts: "2026-12-02T12:00:00Z",
    caused_by_visitor: false,
    payload,
  };
}

const node = (id: string) => screen.getByTestId("decision-graph").querySelector<HTMLElement>(`[data-id="${id}"]`);

beforeAll(() => installReactFlowShims());
beforeEach(() => {
  seq = 10;
  graphStore.getState().reset();
});
afterEach(() => cleanup());

describe("/live page", () => {
  it("is noindex", () => {
    expect(metadata.robots).toMatchObject({ index: false, follow: false });
  });

  it("shows the owner sandbox read-only: no chat, no review buttons, no session", async () => {
    const server = fakeServer();
    const client = createApiClient({ fetch: server.fetch });
    const sources: FakeEventSource[] = [];
    render(
      <LiveWorkspace
        api={client}
        eventSource={(url) => {
          const es = new FakeEventSource(url);
          sources.push(es);
          return es;
        }}
      />,
    );
    // Script B step 1: the seed graph, from the live routes.
    expect(sources.map((s) => s.url)).toEqual([LIVE_EVENTS_URL]);
    sources[0].open();
    await waitFor(() => expect(node("D-004@v3")).toBeTruthy());
    expect(screen.queryByRole("complementary", { name: "Chat" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Chat" })).toBeNull();
    expect(screen.queryByRole("textbox")).toBeNull();

    // Step 3: a ghost from a Slack message appears, still with no review buttons on the page.
    sources[0].push(
      envelope("ghost.proposed", {
        ghost_id: GHOST_ID,
        kind: "revision",
        target_decision_id: "D-004",
        message_id: MESSAGE_ID,
        base_version: 3,
        proposed_text: "Public launch moved a month.",
        proposed_title: null,
        proposed_team: null,
        confidence: 0.8,
        competing_with: [],
        expires_at: "2026-12-02T12:10:00Z",
      }),
    );
    await waitFor(() => expect(node(`ghost:${GHOST_ID}`)).toBeTruthy());
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Reject" })).toBeNull();

    // Step 4: another decision is selected, so the Slack approval shows the badge.
    act(() => graphStore.getState().select("D-001"));
    sources[0].push(
      envelope("decision.revised", {
        decision_id: "D-004",
        version: 4,
        previous_version: 3,
        text: "Public launch moved a month.",
        ghost_id: GHOST_ID,
        source_message_id: MESSAGE_ID,
        confidence: 0.8,
      }),
    );
    await waitFor(() => expect(node("D-004@v4")).toBeTruthy());
    const badge = await screen.findByTestId("new-version-badge");
    expect(badge.dataset.version).toBe("4");
    expect(graphStore.getState().selection).toMatchObject({ decisionId: "D-001" });

    // Read-only: only live reads, never a session, a message or a review.
    expect(server.calls.every((c) => c.startsWith("GET /live/"))).toBe(true);
  });

  it("restarts a closed stream without starting a session", async () => {
    const server = fakeServer();
    const client = createApiClient({ fetch: server.fetch });
    const sources: FakeEventSource[] = [];
    const stop = connectEvents({
      ...liveConnectOptions(client, (url) => {
        const es = new FakeEventSource(url);
        sources.push(es);
        return es;
      }),
      backoffMs: [1],
    });
    try {
      sources[0].fail();
      await waitFor(() => expect(sources).toHaveLength(2));
      expect(sources[1].url).toBe(LIVE_EVENTS_URL);
      expect(server.calls.some((c) => c.includes("/session"))).toBe(false);
    } finally {
      stop();
    }
  });
});
