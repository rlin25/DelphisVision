// Selectors over the graph store. Derived arrays/objects are memoized on their inputs so React
// hooks get a stable reference until the underlying state actually changes.
import type { Decision, DecisionVersion, Ghost, GraphSnapshot } from "../api/client";
import type { GraphState } from "./reducer";

function memo<A extends unknown[], R>(fn: (...args: A) => R): (...args: A) => R {
  let last: { args: A; result: R } | null = null;
  return (...args: A) => {
    if (last && last.args.length === args.length && last.args.every((a, i) => a === args[i])) {
      return last.result;
    }
    const result = fn(...args);
    last = { args, result };
    return result;
  };
}

const snapshotOf = memo(
  (
    decisions: GraphState["decisions"],
    versions: GraphState["versions"],
    edges: GraphState["edges"],
    ghosts: GraphState["ghosts"],
    counter: number,
  ): GraphSnapshot => ({
    decisions: Object.values(decisions),
    versions: Object.values(versions).flat(),
    edges,
    ghosts: Object.values(ghosts),
    last_event_id: `${counter}-0`,
  }),
);

/** The live graph in GraphSnapshot shape (what DecisionGraph renders). Null until loaded. */
export function selectSnapshot(s: GraphState): GraphSnapshot | null {
  if (s.status === "idle" || s.status === "loading" || s.status === "error") return null;
  return snapshotOf(s.decisions, s.versions, s.edges, s.ghosts, s.lastVersionCounter);
}

const ghostList = memo((ghosts: GraphState["ghosts"]): Ghost[] => Object.values(ghosts));

/** Pending ghosts in arrival order, for the chat panel's proposal cards and the graph. */
export function selectPendingGhosts(s: GraphState): Ghost[] {
  return ghostList(s.ghosts);
}

/** Pending ghosts aimed at one decision (competing ghosts share a target). */
export function selectGhostsFor(s: GraphState, decisionId: string): Ghost[] {
  return selectPendingGhosts(s).filter((g) => g.target_decision_id === decisionId);
}

export function selectSelectedDecision(s: GraphState): Decision | null {
  return s.selection ? (s.decisions[s.selection.decisionId] ?? null) : null;
}

export function selectSelectedVersion(s: GraphState): DecisionVersion | null {
  const sel = s.selection;
  if (!sel) return null;
  return (s.versions[sel.decisionId] ?? []).find((v) => v.version === sel.version) ?? null;
}

const NO_VERSIONS: DecisionVersion[] = [];

/** One decision's versions, ascending (the supersession chain and the timeline). */
export function selectVersionsOf(s: GraphState, decisionId: string | null | undefined): DecisionVersion[] {
  return (decisionId && s.versions[decisionId]) || NO_VERSIONS;
}

/** True when a new version arrived while the selection stayed put (the badge is showing). */
export function selectHasNewVersion(s: GraphState): boolean {
  return s.newVersionAvailable !== null;
}

export function selectIsSelected(s: GraphState, decisionId: string, version?: number): boolean {
  const sel = s.selection;
  return !!sel && sel.decisionId === decisionId && (version === undefined || sel.version === version);
}
