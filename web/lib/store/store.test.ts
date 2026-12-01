import { describe, expect, it } from "vitest";
import type { GraphSnapshot } from "../api/client";
import type { EventType, GraphEvent, PayloadByType } from "./events";
import { parseEvent } from "./events";
import { selectPendingGhosts, selectSnapshot, selectVersionsOf } from "./selectors";
import { createGraphStore } from "./store";

const SANDBOX = "11111111-1111-1111-1111-111111111111";
const TS = "2026-12-02T10:00:00Z";

function snapshot(counter = 10): GraphSnapshot {
  return {
    decisions: [
      { decision_id: "D-004", title: "Public launch date", team: "product", status: "active", current_version: 3, owner_id: "P-02" },
      { decision_id: "D-005", title: "Brand name", team: "marketing", status: "active", current_version: 1, owner_id: "P-05" },
    ],
    versions: [
      { decision_id: "D-004", version: 2, kind: "revised", text: "Feb 10", created_at: TS },
      { decision_id: "D-004", version: 1, kind: "created", text: "Jan 20", created_at: TS },
      { decision_id: "D-004", version: 3, kind: "revised", text: "Feb 24", created_at: TS },
      { decision_id: "D-005", version: 1, kind: "created", text: "Tidewell", created_at: TS },
    ],
    edges: [{ from: "D-005", to: "D-004", kind: "relates" }],
    ghosts: [],
    last_event_id: `${counter}-0`,
  };
}

function ev<T extends EventType>(
  type: T,
  seq: number,
  payload: PayloadByType[T],
  extra: Partial<GraphEvent> = {},
): GraphEvent {
  return {
    event_id: `${seq}-0`,
    sandbox_id: SANDBOX,
    type,
    version_counter: seq,
    origin: "system",
    transaction_id: "22222222-2222-2222-2222-222222222222",
    ts: TS,
    payload,
    ...extra,
  } as GraphEvent;
}

const ghost = (seq: number, id = "G-1") =>
  ev("ghost.proposed", seq, {
    ghost_id: id,
    kind: "revision",
    target_decision_id: "D-004",
    message_id: "33333333-3333-3333-3333-333333333333",
    base_version: 3,
    proposed_text: "Mar 24",
    confidence: 0.9,
    competing_with: [],
    expires_at: "2026-12-02T10:10:00Z",
  });

const revised = (seq: number, version: number, extra: Partial<GraphEvent> = {}) =>
  ev(
    "decision.revised",
    seq,
    { decision_id: "D-004", version, previous_version: version - 1, text: `v${version}`, ghost_id: "G-1" },
    extra,
  );

function ready(counter = 10) {
  const store = createGraphStore();
  store.getState().beginLoading();
  store.getState().loadSnapshot(snapshot(counter));
  return store;
}

describe("snapshot", () => {
  it("loads decisions and versions in order and takes the stream position from last_event_id", () => {
    const s = ready(10).getState();
    expect(s.status).toBe("ready");
    expect(s.lastVersionCounter).toBe(10);
    expect(selectVersionsOf(s, "D-004").map((v) => v.version)).toEqual([1, 2, 3]);
    expect(selectSnapshot(s)?.decisions).toHaveLength(2);
  });
});

describe("ordering and duplicates", () => {
  it("applies the next event in order", () => {
    const store = ready(10);
    expect(store.getState().receive(revised(11, 4))).toBe("applied");
    const s = store.getState();
    expect(s.decisions["D-004"].current_version).toBe(4);
    expect(s.lastVersionCounter).toBe(11);
    expect(selectVersionsOf(s, "D-004").map((v) => v.version)).toEqual([1, 2, 3, 4]);
  });

  it("ignores a duplicate event_id", () => {
    const store = ready(10);
    store.getState().receive(ghost(11));
    const before = store.getState();
    expect(store.getState().receive(ghost(11))).toBe("duplicate");
    expect(store.getState()).toBe(before);
  });

  it("ignores an out-of-order event whose version_counter is already applied", () => {
    const store = ready(10);
    store.getState().receive(ghost(11));
    store.getState().receive(revised(12, 4));
    store.getState().receive(revised(13, 5));
    // Arrives after 13: an older revision delivered late.
    expect(store.getState().receive({ ...revised(12, 4), event_id: "12-late" })).toBe("stale");
    const before = store.getState();
    // Same counter as one applied, different id: stale, not a duplicate.
    expect(store.getState().receive({ ...ghost(11, "G-late"), event_id: "late" })).toBe("stale");
    expect(store.getState().receive(revised(12, 4, { event_id: "x" }))).toBe("stale");
    expect(store.getState()).toBe(before);
    expect(store.getState().ghosts["G-late"]).toBeUndefined();
  });

  it("drops events the snapshot already covers", () => {
    const store = ready(10);
    expect(store.getState().receive(revised(9, 4))).toBe("stale");
    expect(store.getState().receive(revised(10, 4))).toBe("stale");
    expect(store.getState().decisions["D-004"].current_version).toBe(3);
  });

  it("drops a decision event whose version is not newer (per-decision guard)", () => {
    const store = ready(10);
    expect(store.getState().receive(revised(11, 3))).toBe("stale");
    const s = store.getState();
    expect(selectVersionsOf(s, "D-004").find((v) => v.version === 3)?.text).toBe("Feb 24");
    // The counter still advances: the event was consumed in order.
    expect(s.lastVersionCounter).toBe(11);
    expect(store.getState().receive(revised(12, 4))).toBe("applied");
  });

  it("asks for a resync when version_counter skips ahead", () => {
    const store = ready(10);
    expect(store.getState().receive(revised(13, 4))).toBe("resync");
    expect(store.getState().status).toBe("resyncing");
    expect(store.getState().decisions["D-004"].current_version).toBe(3);
  });

  it("asks for a resync when a decision version skips ahead", () => {
    const store = ready(10);
    expect(
      store.getState().receive(
        ev("decision.revised", 11, { decision_id: "D-004", version: 6, previous_version: 5, text: "x", ghost_id: "G" }),
      ),
    ).toBe("resync");
  });
});

describe("buffering and resync", () => {
  it("buffers events before the snapshot and replays only the ones after it, in order", () => {
    const store = createGraphStore();
    store.getState().beginLoading();
    expect(store.getState().receive(revised(12, 4))).toBe("buffered");
    expect(store.getState().receive(ghost(10))).toBe("buffered");
    expect(store.getState().receive(ghost(11, "G-2"))).toBe("buffered");
    expect(store.getState().receive(ghost(11, "G-2"))).toBe("duplicate");
    const outcomes = store.getState().loadSnapshot(snapshot(10));
    expect(outcomes).toEqual(["stale", "applied", "applied"]);
    const s = store.getState();
    expect(s.ghosts["G-1"]).toBeUndefined();
    expect(s.ghosts["G-2"]).toBeDefined();
    expect(s.decisions["D-004"].current_version).toBe(4);
    expect(s.buffer).toEqual([]);
  });

  it("on system.resync discards the stream position and reloads from a new snapshot", () => {
    const store = ready(10);
    store.getState().select("D-004");
    store.getState().receive(revised(11, 4));
    const outcome = store.getState().receive(
      ev("system.resync", 40, { reason: "sandbox_reprovisioned" }, { sandbox_id: "new-sandbox" }),
    );
    expect(outcome).toBe("resync");
    expect(store.getState().status).toBe("resyncing");
    // A reprovisioned sandbox restarts its counters: the old event IDs come back as new events.
    expect(store.getState().receive(ev("usage.updated", 2, { used: 1, limit: 5, state: "ok" }, { sandbox_id: "new-sandbox" }))).toBe("buffered");
    store.getState().loadSnapshot(snapshot(1));
    const s = store.getState();
    expect(s.status).toBe("ready");
    expect(s.lastVersionCounter).toBe(2);
    expect(s.usage?.used).toBe(1);
    expect(s.decisions["D-004"].current_version).toBe(3);
    expect(s.selection).toEqual({ decisionId: "D-004", version: 3 });
    expect(store.getState().receive(revised(3, 4, { sandbox_id: "new-sandbox" }))).toBe("applied");
  });

  it("treats a change of sandbox_id as a resync", () => {
    const store = ready(10);
    store.getState().receive(ghost(11));
    expect(store.getState().receive(revised(12, 4, { sandbox_id: "other" }))).toBe("resync");
  });
});

describe("selection", () => {
  it("stays put on a new version and raises the badge", () => {
    const store = ready(10);
    store.getState().select("D-004");
    expect(store.getState().selection).toEqual({ decisionId: "D-004", version: 3 });
    store.getState().receive(revised(11, 4));
    expect(store.getState().selection).toEqual({ decisionId: "D-004", version: 3 });
    expect(store.getState().newVersionAvailable).toEqual({ decisionId: "D-004", version: 4 });
    store.getState().showNewVersion();
    expect(store.getState().selection).toEqual({ decisionId: "D-004", version: 4 });
    expect(store.getState().newVersionAvailable).toBeNull();
  });

  it("jumps when the visitor's own approval caused the change", () => {
    const store = ready(10);
    store.getState().select("D-005");
    store.getState().receive(revised(11, 4, { caused_by_visitor: true }));
    expect(store.getState().selection).toEqual({ decisionId: "D-004", version: 4 });
    expect(store.getState().newVersionAvailable).toBeNull();
  });

  it("raises the badge when another decision is selected, and the selection stays put (Script B step 4)", () => {
    const store = ready(10);
    store.getState().select("D-005");
    store.getState().receive(revised(11, 4));
    expect(store.getState().selection).toEqual({ decisionId: "D-005", version: 1 });
    expect(store.getState().newVersionAvailable).toEqual({ decisionId: "D-004", version: 4 });
    expect(store.getState().focus).toBeNull();
  });

  it("moves the view, without selecting, when nothing is selected", () => {
    const store = ready(10);
    store.getState().receive(revised(11, 4));
    expect(store.getState().selection).toBeNull();
    expect(store.getState().newVersionAvailable).toBeNull();
    expect(store.getState().focus).toEqual({ decisionId: "D-004", version: 4, seq: 1 });
  });
});

describe("ghosts and other events", () => {
  it("tracks pending ghosts for the chat panel until they resolve", () => {
    const store = ready(10);
    store.getState().receive(ghost(11, "G-1"));
    store.getState().receive(ghost(12, "G-2"));
    store.getState().receive(
      ev("ghost.competing", 13, { ...(ghost(0, "G-1").payload as PayloadByType["ghost.proposed"]), competing_with: ["G-2"] }),
    );
    store.getState().receive(ev("adversary.challenge", 14, { ghost_id: "G-2", challenge: "Why?" }));
    let s = store.getState();
    expect(selectPendingGhosts(s).map((g) => g.ghost_id)).toEqual(["G-1", "G-2"]);
    expect(s.ghosts["G-1"].competing_with).toEqual(["G-2"]);
    expect(s.ghosts["G-2"].adversary_challenge).toBe("Why?");
    store.getState().receive(ev("ghost.rejected", 15, { ghost_id: "G-2", reason: "lost_to_competing" }));
    store.getState().receive(revised(16, 4));
    s = store.getState();
    expect(selectPendingGhosts(s)).toEqual([]);
    expect(s.resolvedGhosts).toEqual({ "G-2": "lost_to_competing", "G-1": "approved" });
    // A late proposal for a resolved ghost does not bring it back.
    expect(store.getState().receive(ghost(17, "G-2"))).toBe("stale");
  });

  it("creates and withdraws decisions", () => {
    const store = ready(10);
    store.getState().receive(
      ev("decision.created", 11, { decision_id: "D-020", title: "New thing", team: "finance", version: 1 }),
    );
    store.getState().receive(ev("decision.withdrawn", 12, { decision_id: "D-005", version: 2, ghost_id: "G-9" }));
    const s = store.getState();
    expect(s.decisions["D-020"].current_version).toBe(1);
    expect(s.decisions["D-005"].status).toBe("withdrawn");
    expect(selectVersionsOf(s, "D-005").map((v) => v.kind)).toEqual(["created", "withdrawn"]);
    expect(store.getState().receive(ev("decision.created", 13, { decision_id: "D-020", title: "again", team: "finance", version: 1 }))).toBe("stale");
  });

  it("records evidence, failures, usage and health", () => {
    const store = ready(10);
    const st = store.getState();
    st.receive(ev("evidence.ready", 11, { decision_id: "D-004", quotes: [{ text: "q", source_message_id: "m" }], reconciled: false }));
    st.receive(ev("message.failed", 12, { message_id: "m1", reason: "timeout", retryable: true }));
    st.receive(ev("usage.updated", 13, { used: 2, limit: 5, state: "near_cap" }));
    st.receive(ev("system.degraded", 14, { component: "memory_layer", state: "slow" }));
    const s = store.getState();
    expect(s.evidence["D-004"][3]).toEqual({ version: 3, status: "ready", quotes: [{ text: "q", source_message_id: "m" }], reconciled: false });
    expect(s.failedMessages.m1.reason).toBe("timeout");
    expect(s.usage?.state).toBe("near_cap");
    expect(s.health.memory_layer).toBe("slow");
  });

  it("keeps evidence per version: late evidence for an old version never lands on the newest", () => {
    const store = ready(10);
    const st = store.getState();
    st.receive(ev("evidence.ready", 11, { decision_id: "D-004", version: 2, quotes: [{ text: "old", source_message_id: "m2" }], reconciled: true }));
    st.receive(ev("evidence.unavailable", 12, { decision_id: "D-004", version: 3 }));
    const s = store.getState();
    expect(s.evidence["D-004"][2]).toMatchObject({ version: 2, status: "ready", reconciled: true });
    expect(s.evidence["D-004"][3]).toEqual({ version: 3, status: "unavailable", quotes: [] });
  });
});

describe("parseEvent", () => {
  it("accepts an envelope and rejects junk", () => {
    expect(parseEvent(JSON.stringify(ghost(1)))?.type).toBe("ghost.proposed");
    expect(parseEvent("not json")).toBeNull();
    expect(parseEvent(JSON.stringify({ ...ghost(1), type: "nope" }))).toBeNull();
    expect(parseEvent(JSON.stringify({ ...ghost(1), version_counter: "1" }))).toBeNull();
  });
});
