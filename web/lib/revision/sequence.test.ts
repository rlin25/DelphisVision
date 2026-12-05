// DV-069 Done when: the sequence runs in about 3.6 s; reduced motion is instant. Timing is
// checked against fake timers; the controller never writes to the graph store.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import seedJson from "../../fixtures/graph.seed.json";
import type { GraphSnapshot } from "../api/client";
import { createGraphStore, type GraphEvent, type GraphStore } from "../store";
import { createRevisionSequence, findLastRevision, type RevisionSequence } from "./controller";
import { planSequence, TOKEN_DURATIONS, type SequencePhase } from "./sequence";

const seed = seedJson as GraphSnapshot;

function revised(counter: number, version: number): GraphEvent {
  return {
    event_id: `${counter}-0`,
    sandbox_id: "s-1",
    type: "decision.revised",
    version_counter: counter,
    origin: "external",
    transaction_id: "00000000-0000-0000-0000-000000000001",
    ts: "2026-12-02T11:00:00Z",
    payload: { decision_id: "D-004", version, previous_version: version - 1, text: "Launch moves to March 24.", ghost_id: `G-${version}` },
  } as GraphEvent;
}

describe("planSequence", () => {
  it("runs the full sequence in 3.6 s with the token durations", () => {
    const plan = planSequence(TOKEN_DURATIONS);
    expect(plan.steps).toEqual([
      { phase: "ghost", at: 0 },
      { phase: "approve", at: 900 },
      { phase: "settle", at: 1300 },
      { phase: "settled", at: 2100 },
      { phase: "flash", at: 2700 },
    ]);
    expect(plan.total).toBe(3600);
  });

  it("a live approval starts at the approve step", () => {
    const plan = planSequence(TOKEN_DURATIONS, "approve");
    expect(plan.steps[0]).toEqual({ phase: "approve", at: 0 });
    expect(plan.total).toBe(2700);
  });

  it("reduced motion (or zeroed tokens) has no steps", () => {
    expect(planSequence(TOKEN_DURATIONS, "ghost", true)).toEqual({ steps: [], total: 0 });
    const zero = { ghostIn: 0, approve: 0, split: 0, reroute: 0, flash: 0 };
    expect(planSequence(zero)).toEqual({ steps: [], total: 0 });
  });
});

describe("findLastRevision", () => {
  it("pins D-004's newest revision when the session revised nothing", () => {
    const g = createGraphStore();
    g.getState().loadSnapshot(seed);
    expect(findLastRevision(g.getState())).toEqual({ decisionId: "D-004", version: 3, previousVersion: 2 });
  });

  it("prefers a session revision in the snapshot over the pinned default", () => {
    const g = createGraphStore();
    const versions = [...seed.versions];
    versions.push({
      ...seed.versions.find((v) => v.decision_id === "D-012")!,
      version: 3,
      kind: "revised",
      text: "Revised in this session.",
      source_message_id: "00000000-0000-0000-0000-0000000000aa",
      created_at: "2026-12-01T00:00:00Z",
    });
    g.getState().loadSnapshot({ ...seed, versions });
    expect(findLastRevision(g.getState())).toEqual({ decisionId: "D-012", version: 3, previousVersion: 2 });
  });

  it("falls back to the newest seeded revision when D-004 is absent", () => {
    const g = createGraphStore();
    g.getState().loadSnapshot({ ...seed, versions: seed.versions.filter((v) => v.decision_id !== "D-004") });
    expect(findLastRevision(g.getState())).toEqual({ decisionId: "D-021", version: 2, previousVersion: 1 });
  });

  it("prefers the newest decision event received this session", () => {
    const g = createGraphStore();
    g.getState().loadSnapshot(seed);
    g.getState().receive(revised(1, 4));
    expect(findLastRevision(g.getState())).toEqual({ decisionId: "D-004", version: 4, previousVersion: 3 });
  });

  it("is null with nothing revised", () => {
    expect(findLastRevision({ recentEvents: [], versions: {} })).toBeNull();
  });
});

describe("the sequence controller", () => {
  let graph: GraphStore;
  let seq: RevisionSequence;
  let reduced = false;
  const phase = (): SequencePhase | null => seq.store.getState().run?.phase ?? null;

  beforeEach(() => {
    vi.useFakeTimers();
    reduced = false;
    graph = createGraphStore();
    graph.getState().loadSnapshot(seed);
    seq = createRevisionSequence({ graph, durations: () => TOKEN_DURATIONS, reducedMotion: () => reduced });
  });
  afterEach(() => vi.useRealTimers());

  it("Replay steps through every phase and ends at 3.6 s", () => {
    expect(seq.replay()).toBe(true);
    expect(seq.store.getState().run).toMatchObject({ target: { decisionId: "D-004", version: 3 }, phase: "ghost", replay: true });
    const seen: [number, SequencePhase | null][] = [];
    for (const t of [899, 1, 399, 1, 799, 1, 599, 1, 899, 1]) {
      vi.advanceTimersByTime(t);
      seen.push([Date.now(), phase()]);
    }
    expect(seen.map(([, p]) => p)).toEqual([
      "ghost", "approve", "approve", "settle", "settle", "settled", "settled", "flash", "flash", null,
    ]);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("Replay does not change the graph store", () => {
    const before = graph.getState();
    seq.replay();
    vi.runAllTimers();
    expect(graph.getState()).toBe(before);
  });

  it("reduced motion: Replay is instant, no phase is ever set", () => {
    reduced = true;
    const phases: (SequencePhase | null)[] = [];
    seq.store.subscribe((s) => phases.push(s.run?.phase ?? null));
    expect(seq.replay()).toBe(true);
    expect(phase()).toBeNull();
    expect(vi.getTimerCount()).toBe(0);
    expect(phases).toEqual([]);
  });

  it("a live approval runs from the approve step for 2.7 s", () => {
    const detach = seq.attach();
    graph.getState().receive(revised(1, 4));
    expect(seq.store.getState().run).toMatchObject({ target: { version: 4, previousVersion: 3 }, phase: "approve", replay: false });
    vi.advanceTimersByTime(2699);
    expect(phase()).toBe("flash");
    vi.advanceTimersByTime(1);
    expect(phase()).toBeNull();
    detach();
  });

  it("a new event mid-sequence cuts it short to the final state", () => {
    const detach = seq.attach();
    seq.replay();
    vi.advanceTimersByTime(1000);
    expect(phase()).toBe("approve");
    graph.getState().receive({
      ...revised(1, 4),
      type: "usage.updated",
      payload: { used: 0.01, limit: 0.5, state: "ok" },
    } as GraphEvent);
    expect(phase()).toBeNull();
    expect(vi.getTimerCount()).toBe(0);
    detach();
  });

  it("a second Replay restarts the run", () => {
    seq.replay();
    vi.advanceTimersByTime(2000);
    const first = seq.store.getState().run!.id;
    seq.replay();
    expect(seq.store.getState().run).toMatchObject({ phase: "ghost" });
    expect(seq.store.getState().run!.id).toBeGreaterThan(first);
    vi.advanceTimersByTime(3599);
    expect(phase()).toBe("flash");
    vi.advanceTimersByTime(1);
    expect(phase()).toBeNull();
  });
});
