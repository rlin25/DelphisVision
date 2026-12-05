// @vitest-environment jsdom
// DV-051 Done when: "A typed message becomes a ghost; approve moves a node".
// The page's wiring, with only the network faked: the chat panel talks through the real API client
// (lib/api/client.ts) and the graph store is fed by the real connector (GET /graph plus the SSE
// stream). The fake server answers each request as the API does and pushes the events the worker
// and the approval publish (contracts/events.schema.json), in order.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it } from "vitest";
import seedJson from "../../fixtures/graph.seed.json";
import { API_BASE, ApiError, createApiClient, type GraphSnapshot } from "../../lib/api/client";
import {
  connectEvents,
  graphStore,
  useGraphActions,
  useGraphSnapshot,
  useSelection,
  type EventSourceLike,
} from "../../lib/store";
import { installReactFlowShims } from "../../test/dom";
import { DecisionGraph } from "../graph/DecisionGraph";
import { configureHealth, resetHealth } from "../health";
import { ChatPanel } from "./ChatPanel";

const seed = seedJson as GraphSnapshot;
const SANDBOX = "11111111-1111-1111-1111-111111111111";
const TEXT = "Actually, let's push the launch back a month";
const STATEMENT = "Public launch moved to March 24.";
const MESSAGE_ID = "33333333-3333-3333-3333-333333333333";
const GHOST_ID = "gh_0123456789ab";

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
  push(data: unknown) {
    act(() => void this.onmessage?.call(this, { data: JSON.stringify(data) } as MessageEvent));
  }
}

interface Call {
  method: string;
  path: string;
  body: Record<string, unknown> | null;
}

/** Answers the API routes the page calls, and records every call. */
function fakeServer() {
  const calls: Call[] = [];
  const json = (status: number, body: unknown) =>
    new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
  const fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    expect(url.startsWith(API_BASE)).toBe(true);
    const path = url.slice(API_BASE.length);
    const method = init?.method ?? "GET";
    calls.push({ method, path, body: init?.body ? JSON.parse(String(init.body)) : null });
    if (method === "POST" && path === "/session")
      return json(200, {
        usage: { used_usd: 0, limit_usd: 0.15, state: "ok" },
        suggested_prompts: [TEXT],
        demo_state: "live",
      });
    if (method === "GET" && path === "/graph") return json(200, { ...seed, last_event_id: "10-0" });
    if (method === "POST" && path === "/messages") return json(202, { message_id: MESSAGE_ID, status: "queued" });
    if (method === "POST" && path === `/reviews/${GHOST_ID}`)
      return json(200, { ghost_id: GHOST_ID, result: "applied", decision_id: "D-004", version: 4 });
    return json(404, { code: "not_found", message: `no route ${method} ${path}` });
  };
  return { calls, fetch: fetch as typeof globalThis.fetch };
}

let seq = 10;
function envelope(type: string, payload: Record<string, unknown>, extra: Record<string, unknown> = {}) {
  seq += 1;
  return {
    event_id: `${seq}-0`,
    sandbox_id: SANDBOX,
    type,
    version_counter: seq,
    origin: "external",
    transaction_id: "22222222-2222-2222-2222-222222222222",
    ts: "2026-12-02T12:00:00Z",
    payload,
    ...extra,
  };
}

function Graph() {
  const snapshot = useGraphSnapshot();
  const selection = useSelection();
  const { select } = useGraphActions();
  return snapshot ? <DecisionGraph snapshot={snapshot} selection={selection} onSelectVersion={select} /> : null;
}

const node = (id: string) => screen.getByTestId("decision-graph").querySelector<HTMLElement>(`[data-id="${id}"]`);

beforeAll(() => installReactFlowShims());
beforeEach(() => {
  seq = 10;
  resetHealth();
  // The usage meter (DV-077) re-reads GET /usage after a capacity refusal; no network here.
  configureHealth({
    source: {
      getHealth: async () => ({}),
      getUsage: async () => Promise.reject(new ApiError(404, { code: "not_found", message: "no session" })),
    },
  });
  graphStore.getState().reset();
});
afterEach(() => cleanup());

describe("sim chat loop (DV-051)", () => {
  it("a typed message becomes a ghost; approve moves a node", async () => {
    const server = fakeServer();
    const client = createApiClient({ fetch: server.fetch });
    const sources: FakeEventSource[] = [];
    const stop = connectEvents({
      client,
      eventSource: (url) => {
        const es = new FakeEventSource(url);
        sources.push(es);
        return es;
      },
    });
    render(
      <>
        <ChatPanel api={client} />
        <Graph />
      </>,
    );
    try {
      // The page subscribes to the stream and loads GET /graph.
      expect(sources.map((s) => s.url)).toEqual([`${API_BASE}/events`]);
      const es = sources[0];
      es.open();
      await waitFor(() => expect(node("D-004@v3")).toBeTruthy());
      expect(node("D-004@v4")).toBeNull();

      // A typed message goes out through POST /messages.
      const box = screen.getByRole("textbox", { name: "Message" });
      fireEvent.change(box, { target: { value: TEXT } });
      fireEvent.click(screen.getByRole("button", { name: "Send" }));
      await waitFor(() => expect(server.calls.some((c) => c.path === "/messages")).toBe(true));
      const sent = server.calls.find((c) => c.path === "/messages")!;
      expect(sent.body).toMatchObject({ source: "sim", text: TEXT, origin: "external" });

      // The worker's ghost.proposed arrives on the stream: a ghost node and a pending card.
      es.push(
        envelope("ghost.proposed", {
          ghost_id: GHOST_ID,
          kind: "revision",
          target_decision_id: "D-004",
          message_id: MESSAGE_ID,
          base_version: 3,
          proposed_text: STATEMENT,
          proposed_title: null,
          proposed_team: null,
          confidence: 0.78,
          competing_with: [],
          // Ten minutes from now: a fixed past time makes the card expired and Approve disabled.
          expires_at: new Date(Date.now() + 10 * 60_000).toISOString(),
        }),
      );
      await waitFor(() => expect(node(`ghost:${GHOST_ID}`)).toBeTruthy());
      const card = screen.getByRole("article", { name: "Pending proposal for Public launch date" });
      expect(card.textContent).toContain(STATEMENT);

      // Approve goes out through POST /reviews/{ghost_id}.
      fireEvent.click(within(card).getByRole("button", { name: "Approve" }));
      await waitFor(() => expect(server.calls.some((c) => c.path === `/reviews/${GHOST_ID}`)).toBe(true));
      const review = server.calls.find((c) => c.path === `/reviews/${GHOST_ID}`)!;
      expect(review.method).toBe("POST");
      expect(review.body).toMatchObject({ action: "approve", origin: "external" });
      expect(review.body?.transaction_id).toMatch(/^[0-9a-f-]{36}$/);

      // The approval's decision.revised moves the node: D-004 gains v4, the ghost leaves.
      es.push(
        envelope(
          "decision.revised",
          {
            decision_id: "D-004",
            version: 4,
            previous_version: 3,
            text: STATEMENT,
            ghost_id: GHOST_ID,
            source_message_id: MESSAGE_ID,
            confidence: 0.78,
          },
          { caused_by_visitor: true },
        ),
      );
      await waitFor(() => expect(node("D-004@v4")).toBeTruthy());
      expect(node("D-004@v4")!.querySelector(".dv-node--active")).toBeTruthy();
      expect(node("D-004@v3")!.querySelector(".dv-node--superseded")).toBeTruthy();
      expect(node(`ghost:${GHOST_ID}`)).toBeNull();
      expect(screen.queryByRole("article")).toBeNull();
      const s = graphStore.getState();
      expect(s.decisions["D-004"].current_version).toBe(4);
      expect(s.selection).toEqual({ decisionId: "D-004", version: 4 });
    } finally {
      stop();
    }
  });
});
