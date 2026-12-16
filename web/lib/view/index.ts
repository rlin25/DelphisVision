// View state that is not graph data: the highlight filter (a team or a person) and the short
// history behind the drawer's "← Back to …" link. The graph store stays the one source of what is
// in the graph and what is selected; this store only says how to look at it.
import { createStore } from "zustand/vanilla";
import { useStore } from "zustand";
import seedFile from "../../../seed/seed.json";
import type { GraphSnapshot, Team } from "../api/client";

/** A version's state as the graph and drawer show it. */
export type VersionState = "active" | "superseded" | "withdrawn";
export const STATES: readonly VersionState[] = ["active", "superseded", "withdrawn"];

/** How a person is involved in a decision (GET /decisions/{id} people). */
export type Role = "owner" | "author" | "stakeholder";
export const ROLES: readonly Role[] = ["owner", "author", "stakeholder"];

export type Filter =
  | { kind: "team"; team: Team }
  /** A person's decisions; with `role`, only those where they hold that role. */
  | { kind: "person"; personId: string; role?: Role }
  /** Every version node in that state (matched per node by the graph, not per decision). */
  | { kind: "state"; state: VersionState };

/** How strongly a decision matches the filter: owned (or in the team) vs. involved. */
export type Match = "strong" | "light";

export interface Person {
  person_id: string;
  name: string;
  role: string;
  team: Team | null;
}

export const TEAMS: readonly Team[] = ["product", "engineering", "marketing", "finance"];

// The seed is the people directory and the stakeholder lists: GET /graph carries owners and
// authors (owner_id, author_id) but not names or stakeholders. Decisions made live after the seed
// match a person through owner and author only.
interface SeedShape {
  people: Person[];
  decisions: { decision_id: string; stakeholders?: string[] }[];
}
const seed = seedFile as unknown as SeedShape;

export const PEOPLE: readonly Person[] = seed.people;

const STAKEHOLDERS: Readonly<Record<string, readonly string[]>> = Object.fromEntries(
  seed.decisions.map((d) => [d.decision_id, d.stakeholders ?? []]),
);

export const personById = (id: string | null | undefined): Person | undefined =>
  id ? PEOPLE.find((p) => p.person_id === id) : undefined;

/** "Elena Rossi" -> "elena-rossi", the person's key in the URL. */
export const personSlug = (p: Pick<Person, "name">) =>
  p.name
    .toLowerCase()
    .normalize("NFKD")
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-|-$/g, "");

/** Which decisions match `filter`, by decision id. Decisions left out are dimmed. */
export function relevance(
  snapshot: Pick<GraphSnapshot, "decisions" | "versions">,
  filter: Filter,
  stakeholders: Readonly<Record<string, readonly string[]>> = STAKEHOLDERS,
): Map<string, Match> {
  const out = new Map<string, Match>();
  if (filter.kind === "state") return out;
  if (filter.kind === "team") {
    for (const d of snapshot.decisions) if (d.team === filter.team) out.set(d.decision_id, "strong");
    return out;
  }
  const who = filter.personId;
  if (filter.role) {
    for (const d of snapshot.decisions) {
      const hit =
        filter.role === "owner"
          ? d.owner_id === who
          : filter.role === "stakeholder"
            ? !!stakeholders[d.decision_id]?.includes(who)
            : snapshot.versions.some((v) => v.decision_id === d.decision_id && v.author_id === who);
      if (hit) out.set(d.decision_id, "strong");
    }
    return out;
  }
  for (const d of snapshot.decisions) {
    if (d.owner_id === who) out.set(d.decision_id, "strong");
    else if (stakeholders[d.decision_id]?.includes(who)) out.set(d.decision_id, "light");
  }
  for (const v of snapshot.versions) {
    if (v.author_id === who && !out.has(v.decision_id)) out.set(v.decision_id, "light");
  }
  return out;
}

// ---- URL (?team=product, ?person=elena-rossi[&role=owner] or ?state=active), under the /delphisvision basePath ----

export function filterFromSearch(search: string): Filter | null {
  const q = new URLSearchParams(search);
  const team = q.get("team");
  if (team && (TEAMS as readonly string[]).includes(team)) return { kind: "team", team: team as Team };
  const state = q.get("state");
  if (state && (STATES as readonly string[]).includes(state)) return { kind: "state", state: state as VersionState };
  const key = q.get("person")?.toLowerCase();
  if (key) {
    const p = PEOPLE.find((x) => personSlug(x) === key || x.person_id.toLowerCase() === key);
    const role = q.get("role");
    if (p && role && (ROLES as readonly string[]).includes(role)) return { kind: "person", personId: p.person_id, role: role as Role };
    if (p) return { kind: "person", personId: p.person_id };
  }
  return null;
}

/** `search` with the filter keys replaced by `filter` (other keys, e.g. fixture=ghosts, kept). */
export function searchWithFilter(search: string, filter: Filter | null): string {
  const q = new URLSearchParams(search);
  q.delete("team");
  q.delete("person");
  q.delete("state");
  q.delete("role");
  if (filter?.kind === "state") q.set("state", filter.state);
  if (filter?.kind === "team") q.set("team", filter.team);
  if (filter?.kind === "person") {
    const p = personById(filter.personId);
    q.set("person", p ? personSlug(p) : filter.personId);
    if (filter.role) q.set("role", filter.role);
  }
  const s = q.toString();
  return s ? `?${s}` : "";
}

// ---- the store ----

export interface Place {
  decisionId: string;
  version: number;
}

/** Back links kept, newest last. */
export const HISTORY_LIMIT = 8;

export interface ViewState {
  filter: Filter | null;
  /** Provenance jumps, newest last: where each one came from and where it landed. */
  history: { from: Place; to: Place }[];
  /** Applies `filter`; picking the active filter again clears it. One filter at a time. */
  toggleFilter: (filter: Filter) => void;
  setFilter: (filter: Filter | null) => void;
  /** Records a jump from `from` to `to` (the Provenance links). */
  pushJump: (from: Place, to: Place) => void;
  /** Drops the newest jump and returns where it came from. */
  popJump: () => Place | null;
  reset: () => void;
}

const sameFilter = (a: Filter | null, b: Filter | null) =>
  !!a &&
  !!b &&
  ((a.kind === "team" && b.kind === "team" && a.team === b.team) ||
    (a.kind === "person" && b.kind === "person" && a.personId === b.personId && a.role === b.role) ||
    (a.kind === "state" && b.kind === "state" && a.state === b.state));

export const samePlace = (a: Place | null | undefined, b: Place | null | undefined) =>
  !!a && !!b && a.decisionId === b.decisionId && a.version === b.version;

export function createViewStore() {
  return createStore<ViewState>()((set, get) => ({
    filter: null,
    history: [],
    toggleFilter: (filter) => set({ filter: sameFilter(get().filter, filter) ? null : filter }),
    setFilter: (filter) => set({ filter }),
    pushJump: (from, to) => {
      if (samePlace(from, to)) return;
      set({ history: [...get().history, { from, to }].slice(-HISTORY_LIMIT) });
    },
    popJump: () => {
      const h = get().history;
      const last = h[h.length - 1];
      if (!last) return null;
      set({ history: h.slice(0, -1) });
      return last.from;
    },
    reset: () => set({ filter: null, history: [] }),
  }));
}

export const viewStore = createViewStore();

export function useView<T>(selector: (s: ViewState) => T): T {
  return useStore(viewStore, selector);
}

export const useFilter = () => useView((s) => s.filter);

export const isActive = (current: Filter | null, f: Filter) => sameFilter(current, f);
