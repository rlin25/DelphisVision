// Pure graph state and the event reducer. No React, no zustand: store.ts wraps these.
//
// Ordering rules (contracts/events.schema.json):
// * `version_counter` is event_log.seq, monotonic and gap-free per sandbox. An event whose counter
//   is not greater than the last one applied (or covered by the snapshot's last_event_id) is
//   dropped as stale; an event_id already applied is dropped as a duplicate.
// * A counter that skips ahead means events were missed, so the client asks for a fresh snapshot.
// * Per decision, `payload.version` must move forward: a decision event whose version is not newer
//   than the decision's current_version is dropped, and one that skips a version forces a resync.
// * `system.resync` (and a change of sandbox_id) discards the stream position: the client refetches
//   GET /graph and replays only what arrived after the new snapshot.
import type {
  Decision,
  DecisionVersion,
  Edge,
  Ghost,
  GraphSnapshot,
} from "../api/client";
import {
  seqOf,
  type EvidenceQuote,
  type FailedPayload,
  type GhostResolution,
  type GraphEvent,
  type HealthComponent,
  type DegradedPayload,
  type UsagePayload,
} from "./events";

export interface Selection {
  decisionId: string;
  version: number;
}

/** Live evidence of one version, from `evidence.ready` or `evidence.unavailable`. */
export interface EvidenceState {
  /** The version it is for: payload.version, else the decision's current_version on arrival. */
  version: number;
  status: "ready" | "unavailable";
  quotes: EvidenceQuote[];
  /** False when Postgres and Hindsight disagree (show a flag). Undefined when not reported. */
  reconciled?: boolean;
}

/** Loading phase of the graph. `resyncing` keeps showing the old graph until the new one lands. */
export type GraphStatus = "idle" | "loading" | "ready" | "resyncing" | "error";

export interface GraphState {
  status: GraphStatus;
  error: string | null;
  decisions: Record<string, Decision>;
  /** Versions of each decision, ascending by version. */
  versions: Record<string, DecisionVersion[]>;
  edges: Edge[];
  /** Pending ghosts in arrival order. A ghost leaves this map when it is resolved. */
  ghosts: Record<string, Ghost>;
  /** How each ghost seen this session ended (approved, rejected, expired...). */
  resolvedGhosts: Record<string, GhostResolution>;
  /** Live evidence per decision, then per version. */
  evidence: Record<string, Record<number, EvidenceState>>;
  failedMessages: Record<string, FailedPayload>;
  usage: UsagePayload | null;
  health: Partial<Record<HealthComponent, DegradedPayload["state"]>>;
  selection: Selection | null;
  /**
   * The "new version available" badge: set when a decision got a new version that the visitor's
   * own approval did not cause while something was selected, so the selection stayed put
   * (ACCEPTANCE.md Script B step 4). Any decision, not only the selected one.
   */
  newVersionAvailable: Selection | null;
  /**
   * Where the graph view should move: the version the selection jumped to (caused_by_visitor,
   * or the badge was followed), or a new version that arrived while nothing was selected. `seq`
   * grows with every request so the same target can be focused twice.
   */
  focus: (Selection & { seq: number; /** A Provenance jump: the shorter pan. */ nav?: boolean }) | null;
  sandboxId: string | null;
  /** Highest version_counter applied (or covered by the snapshot). */
  lastVersionCounter: number;
  /** Event IDs applied since the last snapshot, newest last (bounded). */
  appliedEventIds: string[];
  /** Events received while no snapshot is loaded; replayed through the guards once it lands. */
  buffer: GraphEvent[];
  /** The most recent applied decision/ghost events, oldest first, for Replay (DV-069). */
  recentEvents: GraphEvent[];
}

export type ApplyOutcome =
  /** Applied to the graph. */
  | "applied"
  /** Held until a snapshot loads. */
  | "buffered"
  /** Same event_id as one already applied or buffered. */
  | "duplicate"
  /** version_counter or decision version already covered. */
  | "stale"
  /** State cannot be trusted any more: refetch GET /graph. */
  | "resync";

export const MAX_APPLIED_IDS = 500;
export const MAX_RECENT_EVENTS = 50;

export function initialGraphState(): GraphState {
  return {
    status: "idle",
    error: null,
    decisions: {},
    versions: {},
    edges: [],
    ghosts: {},
    resolvedGhosts: {},
    evidence: {},
    failedMessages: {},
    usage: null,
    health: {},
    selection: null,
    newVersionAvailable: null,
    focus: null,
    sandboxId: null,
    lastVersionCounter: 0,
    appliedEventIds: [],
    buffer: [],
    recentEvents: [],
  };
}

function byVersion(a: DecisionVersion, b: DecisionVersion): number {
  return a.version - b.version;
}

/** The selection after the graph changed under it: keep it if it still exists. */
function keepSelection(
  sel: Selection | null,
  decisions: Record<string, Decision>,
  versions: Record<string, DecisionVersion[]>,
): Selection | null {
  if (!sel || !decisions[sel.decisionId]) return null;
  const has = (versions[sel.decisionId] ?? []).some((v) => v.version === sel.version);
  return has ? sel : { decisionId: sel.decisionId, version: decisions[sel.decisionId].current_version };
}

/**
 * Replaces the graph with a GET /graph snapshot. The stream position becomes the snapshot's
 * last_event_id, so buffered (and later) events it already covers are dropped as stale.
 * Selection survives when its decision still exists. Buffered events are not applied here; call
 * drainBuffer afterwards.
 */
export function loadSnapshot(state: GraphState, snapshot: GraphSnapshot): GraphState {
  const decisions: Record<string, Decision> = {};
  for (const d of snapshot.decisions) decisions[d.decision_id] = d;
  const versions: Record<string, DecisionVersion[]> = {};
  for (const v of snapshot.versions) (versions[v.decision_id] ??= []).push(v);
  for (const list of Object.values(versions)) list.sort(byVersion);
  const ghosts: Record<string, Ghost> = {};
  for (const g of snapshot.ghosts) if (g.status === "pending") ghosts[g.ghost_id] = g;

  const selection = keepSelection(state.selection, decisions, versions);
  const nva = state.newVersionAvailable;
  const newVersionAvailable =
    selection &&
    nva &&
    (versions[nva.decisionId] ?? []).some((v) => v.version === nva.version) &&
    !(nva.decisionId === selection.decisionId && nva.version <= selection.version)
      ? nva
      : null;
  return {
    ...state,
    status: "ready",
    error: null,
    decisions,
    versions,
    edges: snapshot.edges,
    ghosts,
    selection,
    newVersionAvailable,
    lastVersionCounter: seqOf(snapshot.last_event_id),
    appliedEventIds: [],
  };
}

/** Applies buffered events in version_counter order (each still goes through the guards). */
export function drainBuffer(state: GraphState): { state: GraphState; outcomes: ApplyOutcome[] } {
  const pending = [...state.buffer].sort((a, b) => a.version_counter - b.version_counter);
  let s: GraphState = { ...state, buffer: [] };
  const outcomes: ApplyOutcome[] = [];
  for (const e of pending) {
    const r = applyEvent(s, e);
    s = r.state;
    outcomes.push(r.outcome);
    if (r.outcome === "resync") break;
  }
  return { state: s, outcomes };
}

/** Marks the graph as waiting for a fresh snapshot; anything buffered so far is discarded. */
export function beginResync(state: GraphState): GraphState {
  return {
    ...state,
    status: state.status === "ready" || state.status === "resyncing" ? "resyncing" : "loading",
    buffer: [],
  };
}

function remember(state: GraphState, e: GraphEvent): Pick<GraphState, "appliedEventIds" | "lastVersionCounter"> {
  const ids = [...state.appliedEventIds, e.event_id];
  if (ids.length > MAX_APPLIED_IDS) ids.splice(0, ids.length - MAX_APPLIED_IDS);
  return { appliedEventIds: ids, lastVersionCounter: e.version_counter };
}

/**
 * Applies one envelope with the ordering and duplicate guards. Pure: returns the next state and
 * what happened. On "resync" the state is already in the resyncing phase; the caller refetches.
 */
export function applyEvent(
  state: GraphState,
  e: GraphEvent,
): { state: GraphState; outcome: ApplyOutcome } {
  if (e.type === "system.resync") {
    return { state: beginResync({ ...state, sandboxId: e.sandbox_id }), outcome: "resync" };
  }

  if (state.status !== "ready") {
    if (state.buffer.some((b) => b.event_id === e.event_id)) return { state, outcome: "duplicate" };
    return { state: { ...state, buffer: [...state.buffer, e] }, outcome: "buffered" };
  }
  if (state.sandboxId !== null && e.sandbox_id !== state.sandboxId) {
    // A new sandbox behind the same cookie: its counters restart, so nothing here is comparable.
    return { state: beginResync({ ...state, sandboxId: e.sandbox_id }), outcome: "resync" };
  }
  if (state.appliedEventIds.includes(e.event_id)) return { state, outcome: "duplicate" };
  if (e.version_counter <= state.lastVersionCounter) return { state, outcome: "stale" };
  if (e.version_counter > state.lastVersionCounter + 1) {
    // seq is gap-free, so a jump means the stream lost events this client never saw.
    return { state: beginResync(state), outcome: "resync" };
  }

  const base: GraphState = { ...state, sandboxId: e.sandbox_id, ...remember(state, e) };
  const next = reduce(base, e);
  if (next === "stale") return { state: base, outcome: "stale" };
  if (next === "resync") return { state: beginResync(base), outcome: "resync" };
  const recentEvents = [...next.recentEvents, e];
  if (recentEvents.length > MAX_RECENT_EVENTS) recentEvents.splice(0, recentEvents.length - MAX_RECENT_EVENTS);
  return { state: { ...next, recentEvents }, outcome: "applied" };
}

function withoutGhost(state: GraphState, ghostId: string, why: GhostResolution): Partial<GraphState> {
  const ghosts = { ...state.ghosts };
  delete ghosts[ghostId];
  for (const [id, g] of Object.entries(ghosts)) {
    if (g.competing_with?.includes(ghostId)) {
      ghosts[id] = { ...g, competing_with: g.competing_with.filter((c) => c !== ghostId) };
    }
  }
  return { ghosts, resolvedGhosts: { ...state.resolvedGhosts, [ghostId]: why } };
}

function focusOn(state: GraphState, target: Selection): GraphState["focus"] {
  return { ...target, seq: (state.focus?.seq ?? 0) + 1 };
}

/**
 * Selection, badge and view after `decisionId` reached `version` (DECISIONS.md "UI behavior",
 * ACCEPTANCE.md Script B step 4, events.schema.json caused_by_visitor):
 * * the visitor's own approval: the selection jumps to the new version and the view follows;
 * * nothing selected: the view follows to the new version, nothing gets selected;
 * * anything selected (that decision or another): the selection stays put and the badge offers
 *   the new version.
 */
function follow(
  state: GraphState,
  e: GraphEvent,
  decisionId: string,
  version: number,
): Pick<GraphState, "selection" | "newVersionAvailable" | "focus"> {
  const target = { decisionId, version };
  if (e.caused_by_visitor) return { selection: target, newVersionAvailable: null, focus: focusOn(state, target) };
  if (!state.selection) return { selection: null, newVersionAvailable: null, focus: focusOn(state, target) };
  return { selection: state.selection, newVersionAvailable: target, focus: state.focus };
}

function addVersion(state: GraphState, v: DecisionVersion): Record<string, DecisionVersion[]> {
  const list = (state.versions[v.decision_id] ?? []).filter((x) => x.version !== v.version);
  return { ...state.versions, [v.decision_id]: [...list, v].sort(byVersion) };
}

/** Decision-level guard shared by revised and withdrawn. */
function checkVersion(
  state: GraphState,
  decisionId: string,
  version: number,
  previous: number,
): Decision | "stale" | "resync" {
  const d = state.decisions[decisionId];
  if (!d) return "resync";
  if (version <= d.current_version) return "stale";
  if (previous !== d.current_version) return "resync";
  return d;
}

function reduce(state: GraphState, e: GraphEvent): GraphState | "stale" | "resync" {
  switch (e.type) {
    case "decision.created": {
      const p = e.payload;
      const existing = state.decisions[p.decision_id];
      if (existing && existing.current_version >= p.version) return "stale";
      const ghost = Object.values(state.ghosts).find(
        (g) => g.kind === "new_decision" && p.source_message_id && g.message_id === p.source_message_id,
      );
      const decision: Decision = {
        decision_id: p.decision_id,
        title: p.title,
        team: p.team,
        status: "active",
        current_version: p.version,
        owner_id: p.owner ?? null,
      };
      const version: DecisionVersion = {
        decision_id: p.decision_id,
        version: p.version,
        kind: "created",
        text: ghost?.proposed_text ?? p.title,
        confidence: ghost?.confidence ?? null,
        source_message_id: p.source_message_id ?? null,
        created_at: e.ts,
      };
      return {
        ...state,
        ...(ghost ? withoutGhost(state, ghost.ghost_id, "approved") : {}),
        decisions: { ...state.decisions, [p.decision_id]: decision },
        versions: addVersion(state, version),
        ...follow(state, e, p.decision_id, p.version),
      };
    }
    case "decision.revised": {
      const p = e.payload;
      const d = checkVersion(state, p.decision_id, p.version, p.previous_version);
      if (typeof d === "string") return d;
      const version: DecisionVersion = {
        decision_id: p.decision_id,
        version: p.version,
        kind: "revised",
        text: p.text,
        confidence: p.confidence ?? null,
        source_message_id: p.source_message_id ?? null,
        created_at: e.ts,
      };
      return {
        ...state,
        ...withoutGhost(state, p.ghost_id, "approved"),
        decisions: { ...state.decisions, [d.decision_id]: { ...d, current_version: p.version, status: "active" } },
        versions: addVersion(state, version),
        ...follow(state, e, p.decision_id, p.version),
      };
    }
    case "decision.withdrawn": {
      const p = e.payload;
      const d = checkVersion(state, p.decision_id, p.version, p.version - 1);
      if (typeof d === "string") return d;
      const ghost = state.ghosts[p.ghost_id];
      const version: DecisionVersion = {
        decision_id: p.decision_id,
        version: p.version,
        kind: "withdrawn",
        text: ghost?.proposed_text ?? "",
        confidence: ghost?.confidence ?? null,
        source_message_id: p.source_message_id ?? null,
        created_at: e.ts,
      };
      return {
        ...state,
        ...withoutGhost(state, p.ghost_id, "approved"),
        decisions: { ...state.decisions, [d.decision_id]: { ...d, current_version: p.version, status: "withdrawn" } },
        versions: addVersion(state, version),
        ...follow(state, e, p.decision_id, p.version),
      };
    }
    case "ghost.proposed":
    case "ghost.competing": {
      const p = e.payload;
      if (state.resolvedGhosts[p.ghost_id]) return "stale";
      const prev = state.ghosts[p.ghost_id];
      const ghost: Ghost = {
        ...prev,
        ghost_id: p.ghost_id,
        kind: p.kind,
        target_decision_id: p.target_decision_id ?? null,
        base_version: p.base_version ?? null,
        message_id: p.message_id,
        proposed_text: p.proposed_text ?? prev?.proposed_text ?? "",
        proposed_title: p.proposed_title ?? null,
        proposed_team: p.proposed_team ?? null,
        confidence: p.confidence,
        competing_with: p.competing_with ?? [],
        candidate_source: p.candidate_source !== undefined ? p.candidate_source : (prev?.candidate_source ?? null),
        candidate_matches: p.candidate_matches !== undefined ? p.candidate_matches : (prev?.candidate_matches ?? null),
        status: "pending",
        expires_at: p.expires_at,
      };
      return { ...state, ghosts: { ...state.ghosts, [p.ghost_id]: ghost } };
    }
    case "ghost.rejected":
    case "ghost.expired":
      return { ...state, ...withoutGhost(state, e.payload.ghost_id, e.payload.reason) };
    case "adversary.challenge": {
      const g = state.ghosts[e.payload.ghost_id];
      if (!g) return "stale";
      return {
        ...state,
        ghosts: { ...state.ghosts, [g.ghost_id]: { ...g, adversary_challenge: e.payload.challenge } },
      };
    }
    case "evidence.ready":
    case "evidence.unavailable": {
      const p = e.payload;
      const version = p.version ?? state.decisions[p.decision_id]?.current_version ?? 0;
      const entry: EvidenceState =
        e.type === "evidence.ready"
          ? { version, status: "ready", quotes: e.payload.quotes, reconciled: e.payload.reconciled }
          : { version, status: "unavailable", quotes: [] };
      return {
        ...state,
        evidence: {
          ...state.evidence,
          [p.decision_id]: { ...state.evidence[p.decision_id], [version]: entry },
        },
      };
    }
    case "message.failed":
      return {
        ...state,
        failedMessages: { ...state.failedMessages, [e.payload.message_id]: e.payload },
      };
    case "usage.updated":
      return { ...state, usage: e.payload };
    case "system.degraded":
      return { ...state, health: { ...state.health, [e.payload.component]: e.payload.state } };
    default:
      return "stale";
  }
}

/**
 * Selects a decision (its current version unless one is given). The badge stays unless the new
 * selection already shows its version (or a later one); clearing the selection clears the badge.
 */
export function select(state: GraphState, decisionId: string | null, version?: number): GraphState {
  if (decisionId === null) return { ...state, selection: null, newVersionAvailable: null };
  const d = state.decisions[decisionId];
  if (!d) return state;
  const v = version ?? d.current_version;
  const nva = state.newVersionAvailable;
  const answered = nva !== null && nva.decisionId === decisionId && v >= nva.version;
  return { ...state, selection: { decisionId, version: v }, newVersionAvailable: answered ? null : nva };
}

/** Selects `decisionId` at `version` (default: current) and moves the view there (Provenance links). */
export function navigateTo(state: GraphState, decisionId: string, version?: number): GraphState {
  const next = select(state, decisionId, version);
  if (next === state || !next.selection) return state;
  return { ...next, focus: { ...next.selection, seq: (state.focus?.seq ?? 0) + 1, nav: true } };
}

/** Follows the badge: selects the version it offers and moves the view there. */
export function showNewVersion(state: GraphState): GraphState {
  const nva = state.newVersionAvailable;
  if (!nva) return state;
  return { ...select(state, nva.decisionId, nva.version), newVersionAvailable: null, focus: focusOn(state, nva) };
}
