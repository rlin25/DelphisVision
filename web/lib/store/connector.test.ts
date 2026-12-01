import { afterEach, describe, expect, it, vi } from "vitest";
import type { ApiClient, GraphSnapshot } from "../api/client";
import { connectEvents, type EventSourceLike } from "./connector";
import { createGraphStore } from "./store";

const SANDBOX = "11111111-1111-1111-1111-111111111111";

class FakeEventSource implements EventSourceLike {
  readyState = 0;
  onopen: EventSourceLike["onopen"] = null;
  onmessage: EventSourceLike["onmessage"] = null;
  onerror: EventSourceLike["onerror"] = null;
  closed = false;
  constructor(readonly url: string) {}
  close() {
    this.closed = true;
    this.readyState = 2;
  }
  open() {
    this.readyState = 1;
    this.onopen?.call(this, new Event("open"));
  }
  send(data: unknown) {
    this.onmessage?.call(this, { data: JSON.stringify(data) } as MessageEvent);
  }
  fail(closed: boolean) {
    this.readyState = closed ? 2 : 0;
    this.onerror?.call(this, new Event("error"));
  }
}

function snap(counter: number, current = 1): GraphSnapshot {
  return {
    decisions: [{ decision_id: "D-001", title: "t", team: "product", status: "active", current_version: current }],
    versions: Array.from({ length: current }, (_, i) => ({
      decision_id: "D-001",
      version: i + 1,
      kind: i ? ("revised" as const) : ("created" as const),
      text: `v${i + 1}`,
      created_at: "2026-12-02T10:00:00Z",
    })),
    edges: [],
    ghosts: [],
    last_event_id: `${counter}-0`,
  };
}

function revised(seq: number, version: number) {
  return {
    event_id: `${seq}-0`,
    sandbox_id: SANDBOX,
    type: "decision.revised",
    version_counter: seq,
    origin: "system",
    transaction_id: "22222222-2222-2222-2222-222222222222",
    ts: "2026-12-02T10:00:00Z",
    payload: { decision_id: "D-001", version, previous_version: version - 1, text: `v${version}`, ghost_id: "G" },
  };
}

function setup(snapshots: GraphSnapshot[]) {
  const store = createGraphStore();
  const sources: FakeEventSource[] = [];
  const fetchSnapshot = vi.fn(async () => {
    const next = snapshots.shift();
    if (!next) throw new Error("no snapshot");
    return next;
  });
  const startSession = vi.fn(async () => ({}));
  const client = { startSession } as unknown as ApiClient;
  const stop = connectEvents({
    store,
    client,
    eventsUrl: "/events",
    fetchSnapshot,
    backoffMs: [100],
    eventSource: (url) => {
      const es = new FakeEventSource(url);
      sources.push(es);
      return es;
    },
  });
  return { store, sources, fetchSnapshot, startSession, stop };
}

afterEach(() => vi.useRealTimers());

describe("connectEvents", () => {
  it("subscribes before the snapshot and drops events the snapshot covers", async () => {
    const { store, sources, stop } = setup([snap(5, 2)]);
    expect(sources).toHaveLength(1);
    sources[0].open();
    sources[0].send(revised(5, 2)); // already in the snapshot
    sources[0].send(revised(6, 3));
    await vi.waitFor(() => expect(store.getState().status).toBe("ready"));
    expect(store.getState().decisions["D-001"].current_version).toBe(3);
    expect(store.getState().lastVersionCounter).toBe(6);
    expect(store.getState().connection).toBe("open");
    stop();
    expect(sources[0].closed).toBe(true);
  });

  it("refetches the snapshot on system.resync", async () => {
    const { store, sources, fetchSnapshot, stop } = setup([snap(1), snap(30, 4)]);
    await vi.waitFor(() => expect(store.getState().status).toBe("ready"));
    sources[0].send({ ...revised(30, 0), type: "system.resync", payload: { reason: "stream_trimmed" } });
    await vi.waitFor(() => expect(fetchSnapshot).toHaveBeenCalledTimes(2));
    await vi.waitFor(() => expect(store.getState().status).toBe("ready"));
    expect(store.getState().decisions["D-001"].current_version).toBe(4);
    expect(store.getState().lastVersionCounter).toBe(30);
    stop();
  });

  it("lets the browser reconnect on a transient error and keeps the same stream", async () => {
    const { store, sources, stop } = setup([snap(1)]);
    await vi.waitFor(() => expect(store.getState().status).toBe("ready"));
    sources[0].fail(false);
    expect(store.getState().connection).toBe("reconnecting");
    sources[0].open();
    expect(store.getState().connection).toBe("open");
    expect(sources).toHaveLength(1);
    stop();
  });

  it("restarts the session, the stream and the snapshot when the stream closes (404)", async () => {
    vi.useFakeTimers();
    const { store, sources, fetchSnapshot, startSession, stop } = setup([snap(3), snap(1)]);
    await vi.waitFor(() => expect(store.getState().status).toBe("ready"));
    sources[0].fail(true);
    expect(store.getState().connection).toBe("closed");
    expect(sources[0].closed).toBe(true);
    await vi.advanceTimersByTimeAsync(100);
    expect(startSession).toHaveBeenCalledTimes(1);
    expect(sources).toHaveLength(2);
    await vi.waitFor(() => expect(fetchSnapshot).toHaveBeenCalledTimes(2));
    await vi.waitFor(() => expect(store.getState().lastVersionCounter).toBe(1));
    stop();
  });
});
