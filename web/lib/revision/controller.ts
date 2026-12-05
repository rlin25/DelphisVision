// Runs the revision sequence over the graph store (DV-069). The sequence is presentation only:
// it never writes to the graph store and never touches the network. The live graph already holds
// the final state; a run only adds phase classes on top of it for about 3.6 s.
//
// * A live approval (a decision.* event applied by the store) starts a run at `approve`.
// * Replay re-runs the last revision from stored data: the store's recent events, or failing
//   that the newest session revision in the loaded GET /graph snapshot, or failing that D-004's
//   newest seeded revision (the launch-date story). No POST, no model call, no fetch of any kind.
// * Any other event arriving mid-run cuts the run short: the final state shows at once.
// * Reduced motion: a run has no steps, so nothing is animated and the state is final at once.
import { createStore, type StoreApi } from "zustand/vanilla";
import { graphStore, type GraphState, type GraphStore } from "../store";
import { planSequence, prefersReducedMotion, readDurations, type Durations, type SequencePhase } from "./sequence";

export interface RevisionTarget {
  decisionId: string;
  version: number;
  /** The version this one replaced, or null for a new decision. */
  previousVersion: number | null;
}

export interface SequenceRun {
  /** Grows with every run, so the same target can be animated twice. */
  id: number;
  target: RevisionTarget;
  phase: SequencePhase;
  replay: boolean;
}

export interface RevisionSequenceState {
  run: SequenceRun | null;
}

export interface RevisionSequenceOptions {
  /** The graph store whose stored data Replay reads and whose events drive live runs. */
  graph?: GraphStore;
  /** Motion durations; read from the CSS tokens by default. */
  durations?: () => Durations;
  /** prefers-reduced-motion; read from matchMedia by default. */
  reducedMotion?: () => boolean;
}

export interface RevisionSequence {
  store: StoreApi<RevisionSequenceState>;
  /** Starts a run (cutting any run in progress). Returns the run's total length in ms. */
  play: (target: RevisionTarget, from?: "ghost" | "approve", replay?: boolean) => number;
  /** Replays the last revision from stored data. False when there is none to replay. */
  replay: () => boolean;
  /** Ends any run now; the plain final state shows. */
  cut: () => void;
  /** Follows the graph store: live approvals start runs, other events cut them. Returns detach. */
  attach: () => () => void;
  /** The revision Replay would re-run, or null. */
  lastRevision: () => RevisionTarget | null;
}

/** The seed's showcase revision chain: Replay pins it when the session has no revision of its own. */
export const REPLAY_DEFAULT_DECISION = "D-004";

/**
 * The revision Replay re-runs. In order: the newest decision event received this session; else the
 * newest revision in the snapshot that came from a chat message (an approved ghost carries the
 * message it came from, seeded history does not); else the newest revision of D-004, the launch-date
 * story the demo is built around; else the newest seeded revision of any decision.
 */
export function findLastRevision(s: Pick<GraphState, "recentEvents" | "versions">): RevisionTarget | null {
  for (let i = s.recentEvents.length - 1; i >= 0; i--) {
    const e = s.recentEvents[i];
    if (e.type === "decision.revised") {
      return { decisionId: e.payload.decision_id, version: e.payload.version, previousVersion: e.payload.previous_version };
    }
    if (e.type === "decision.withdrawn") {
      return { decisionId: e.payload.decision_id, version: e.payload.version, previousVersion: e.payload.version - 1 };
    }
    if (e.type === "decision.created") {
      return { decisionId: e.payload.decision_id, version: e.payload.version, previousVersion: null };
    }
  }
  type Candidate = { target: RevisionTarget; at: number };
  let session: Candidate | null = null;
  let pinned: Candidate | null = null;
  let any: Candidate | null = null;
  const newer = (best: Candidate | null, c: Candidate) =>
    !best || c.at > best.at || (c.at === best.at && c.target.decisionId > best.target.decisionId) ? c : best;
  for (const list of Object.values(s.versions)) {
    for (const v of list) {
      if (v.version < 2 || v.kind === "created") continue;
      const c: Candidate = {
        target: { decisionId: v.decision_id, version: v.version, previousVersion: v.version - 1 },
        at: Date.parse(v.created_at),
      };
      if (v.source_message_id) session = newer(session, c);
      if (v.decision_id === REPLAY_DEFAULT_DECISION) pinned = newer(pinned, c);
      any = newer(any, c);
    }
  }
  return (session ?? pinned ?? any)?.target ?? null;
}

export function createRevisionSequence(options: RevisionSequenceOptions = {}): RevisionSequence {
  const durations = options.durations ?? readDurations;
  const reducedMotion = options.reducedMotion ?? prefersReducedMotion;
  const store = createStore<RevisionSequenceState>()(() => ({ run: null }));
  let timers: ReturnType<typeof setTimeout>[] = [];
  let nextId = 0;
  const graph = options.graph ?? graphStore;

  const clearTimers = () => {
    for (const t of timers) clearTimeout(t);
    timers = [];
  };

  const cut = () => {
    clearTimers();
    if (store.getState().run) store.setState({ run: null });
  };

  const play: RevisionSequence["play"] = (target, from = "ghost", replay = false) => {
    cut();
    const plan = planSequence(durations(), from, reducedMotion());
    if (plan.steps.length === 0) return 0;
    const id = ++nextId;
    const [first, ...rest] = plan.steps;
    store.setState({ run: { id, target, phase: first.phase, replay } });
    for (const step of rest) {
      timers.push(
        setTimeout(() => {
          const run = store.getState().run;
          if (run?.id === id) store.setState({ run: { ...run, phase: step.phase } });
        }, step.at),
      );
    }
    timers.push(
      setTimeout(() => {
        if (store.getState().run?.id === id) store.setState({ run: null });
        timers = [];
      }, plan.total),
    );
    return plan.total;
  };

  const lastRevision = () => findLastRevision(graph.getState());

  const replay = () => {
    const target = lastRevision();
    if (!target) return false;
    play(target, "ghost", true);
    return true;
  };

  const attach = () => {
    const unsubscribe = graph.subscribe((next, prev) => {
      if (next.lastVersionCounter === prev.lastVersionCounter && next.status === prev.status) return;
      const newest = next.recentEvents[next.recentEvents.length - 1];
      const live =
        newest &&
        newest !== prev.recentEvents[prev.recentEvents.length - 1] &&
        newest.version_counter === next.lastVersionCounter &&
        newest.type.startsWith("decision.");
      if (!live) return cut();
      const target = findLastRevision({ recentEvents: [newest], versions: {} });
      if (target) play(target, "approve");
    });
    return () => {
      unsubscribe();
      cut();
    };
  };

  return { store, play, replay, cut, attach, lastRevision };
}

/** The app's sequence. Tests make their own with createRevisionSequence(). */
export const revisionSequence: RevisionSequence = createRevisionSequence();
