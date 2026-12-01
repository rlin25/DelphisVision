"use client";
// The visitor's usage meter state (DV-077), one answer for the header meter, the health panel and
// the chat: the live usage.updated payload, GET /usage (or POST /session's usage) behind it, and
// the last 429 `at_capacity` refusal. Backend states come from DV-071: ok / near_cap /
// at_capacity per session, plus the global daily cap (global_state, 429 with retry_after_seconds).
import { useEffect } from "react";
import { useStore } from "zustand";
import type { Usage } from "../../lib/api/client";
import { graphStore, type GraphStatus, type GraphStore, type UsagePayload } from "../../lib/store";
import { asUsage } from "./format";
import { loadUsage, useHealthState, type CapacityRefusal } from "./healthStore";

/** What the visitor sees: `at_capacity` when either their session or the whole demo is capped. */
export type MeterState = Usage["state"];

export interface VisitorUsage {
  /** The meter's numbers, or null before anything is known (shown as an empty meter). */
  usage: Usage | null;
  state: MeterState;
  /** Why new messages are paused: this visit's budget, or the demo's daily cap. */
  capScope: "session" | "global" | null;
  /** When the daily cap reopens (ms epoch), when the server said. */
  reopensAt: number | null;
}

/** Merges the three sources. Pure, so the tests can pin every state. */
export function visitorUsage(
  live: UsagePayload | null,
  polled: Usage | null,
  capacity: CapacityRefusal | null,
  now = Date.now(),
): VisitorUsage {
  const fromStream = asUsage(live);
  // Spend only grows within a session, so the larger reading is the newer one. A usage.updated
  // payload carries no global_state or estimate; keep the polled global_state behind it.
  const usage: Usage | null =
    fromStream && !(polled && polled.used_usd >= fromStream.used_usd)
      ? { ...fromStream, ...(polled?.global_state ? { global_state: polled.global_state } : {}) }
      : polled;
  const refusal = capacity && (capacity.reopensAt === null || capacity.reopensAt > now) ? capacity : null;
  const globalCapped = usage?.global_state === "at_capacity" || refusal?.scope === "global";
  const sessionCapped = usage?.state === "at_capacity" || refusal?.scope === "session";
  if (globalCapped) {
    return { usage, state: "at_capacity", capScope: "global", reopensAt: refusal?.reopensAt ?? null };
  }
  if (sessionCapped) return { usage, state: "at_capacity", capScope: "session", reopensAt: null };
  return { usage, state: usage?.state ?? "ok", capScope: null, reopensAt: null };
}

export function useVisitorUsage(store: GraphStore = graphStore): VisitorUsage {
  const live = useStore(store, (s) => s.usage);
  const polled = useHealthState((s) => s.usage);
  const capacity = useHealthState((s) => s.capacity);
  return visitorUsage(live, polled, capacity);
}

const ready = (status: GraphStatus) => status !== "idle" && status !== "loading";

/**
 * Loads GET /usage for a meter shown outside the health panel: on mount, and again once the graph
 * connection has established the session (a first visit has none until then).
 */
export function useUsageLoading(store: GraphStore = graphStore): void {
  useEffect(() => {
    void loadUsage();
    let loadedOnReady = ready(store.getState().status);
    let lastState = store.getState().usage?.state ?? null;
    return store.subscribe((s) => {
      if (!loadedOnReady && ready(s.status)) {
        loadedOnReady = true;
        void loadUsage();
      }
      // Crossing into near_cap or at_capacity: re-read GET /usage for the messages-left estimate
      // and global_state, which usage.updated does not carry.
      const state = s.usage?.state ?? null;
      if (state !== lastState) {
        lastState = state;
        if (state && state !== "ok") void loadUsage(true);
      }
    });
  }, [store]);
}

/** "in about 5 h", "in about 20 min", or "soon". */
export function reopensIn(reopensAt: number | null, now = Date.now()): string {
  if (reopensAt === null) return "tomorrow";
  const min = Math.max(0, Math.round((reopensAt - now) / 60_000));
  if (min < 1) return "in a moment";
  if (min < 90) return `in about ${min} min`;
  return `in about ${Math.round(min / 60)} h`;
}
