// The one Zustand store behind the graph, timeline, evidence, people and chat panels
// (DECISIONS.md "UI behavior"). State transitions live in reducer.ts; this file wires them to zustand.
import { createStore, type StoreApi } from "zustand/vanilla";
import type { GraphSnapshot } from "../api/client";
import type { GraphEvent } from "./events";
import {
  applyEvent,
  beginResync,
  drainBuffer,
  initialGraphState,
  loadSnapshot,
  navigateTo,
  select,
  showNewVersion,
  type ApplyOutcome,
  type GraphState,
} from "./reducer";

/** Event stream state. `reconnecting`: the browser is retrying with Last-Event-ID. */
export type ConnectionState = "idle" | "connecting" | "open" | "reconnecting" | "closed";

export interface GraphActions {
  /** Applies a GET /graph snapshot, then any events buffered while it loaded. "resync" in the
   *  result means a buffered event showed the snapshot is already behind: fetch again. */
  loadSnapshot: (snapshot: GraphSnapshot) => ApplyOutcome[];
  /** Applies one stream envelope through the ordering and duplicate guards. */
  receive: (event: GraphEvent) => ApplyOutcome;
  /** Starts buffering events while a snapshot is (re)fetched. */
  beginLoading: () => void;
  setError: (message: string) => void;
  setConnection: (connection: ConnectionState) => void;
  /** Selects a decision at `version` (default: its current version). null clears the selection. */
  select: (decisionId: string | null, version?: number) => void;
  /** Selects a decision at `version` (default: current) and pans the graph to it. */
  navigate: (decisionId: string, version?: number) => void;
  /** Moves the selection (and the view) to the version the "new version available" badge offers. */
  showNewVersion: () => void;
  /** Hides the badge without moving the selection. */
  dismissNewVersion: () => void;
  reset: () => void;
}

export type GraphStoreState = GraphState & { connection: ConnectionState } & GraphActions;
export type GraphStore = StoreApi<GraphStoreState>;

export function createGraphStore(): GraphStore {
  return createStore<GraphStoreState>()((set, get) => {
    const data = (): GraphState => get();
    return {
      ...initialGraphState(),
      connection: "idle",

      loadSnapshot: (snapshot) => {
        const { state, outcomes } = drainBuffer(loadSnapshot(data(), snapshot));
        set(state);
        return outcomes;
      },
      receive: (event) => {
        const { state, outcome } = applyEvent(data(), event);
        if (state !== data()) set(state);
        return outcome;
      },
      beginLoading: () => set(beginResync(data())),
      setError: (message) => set({ status: "error", error: message }),
      setConnection: (connection) => set({ connection }),
      select: (decisionId, version) => set(select(data(), decisionId, version)),
      navigate: (decisionId, version) => set(navigateTo(data(), decisionId, version)),
      showNewVersion: () => set(showNewVersion(data())),
      dismissNewVersion: () => set({ newVersionAvailable: null }),
      reset: () => set({ ...initialGraphState(), connection: "idle" }),
    };
  });
}

/** The app's store. Tests make their own with createGraphStore(). */
export const graphStore: GraphStore = createGraphStore();
