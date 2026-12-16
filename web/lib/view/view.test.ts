// Highlight filter: who and what counts as relevant, the URL form, and the back-link history.
import { beforeEach, describe, expect, it } from "vitest";
import seedJson from "../../fixtures/graph.seed.json";
import type { GraphSnapshot } from "../api/client";
import { createViewStore, filterFromSearch, HISTORY_LIMIT, relevance, searchWithFilter } from "./index";

const seed = seedJson as GraphSnapshot;
const byMatch = (m: Map<string, string>, kind: string) => [...m].filter(([, k]) => k === kind).map(([id]) => id).sort();

describe("relevance", () => {
  it("a team matches every decision in its lane, strongly", () => {
    const m = relevance(seed, { kind: "team", team: "product" });
    expect(byMatch(m, "strong")).toEqual(["D-002", "D-004", "D-010", "D-015", "D-018", "D-023", "D-024"]);
    expect(byMatch(m, "light")).toEqual([]);
  });

  it("a person: owned decisions strongly, stakeholder and author lightly, the rest not at all", () => {
    const m = relevance(seed, { kind: "person", personId: "P-02" });
    expect(byMatch(m, "strong")).toEqual(["D-002", "D-004", "D-010", "D-015", "D-018", "D-024"]);
    expect(byMatch(m, "light")).toEqual(["D-006", "D-007", "D-008", "D-017", "D-023"]);
    expect(m.has("D-001")).toBe(false);
  });

  it("a person in a role: only the decisions where they hold it, all strong", () => {
    const owner = relevance(seed, { kind: "person", personId: "P-02", role: "owner" });
    expect(byMatch(owner, "strong")).toEqual(["D-002", "D-004", "D-010", "D-015", "D-018", "D-024"]);
    const stake = relevance(seed, { kind: "person", personId: "P-02", role: "stakeholder" });
    expect(byMatch(stake, "strong")).toEqual(["D-006", "D-007", "D-008", "D-017", "D-023"]);
    const author = relevance(seed, { kind: "person", personId: "P-07", role: "author" });
    expect(byMatch(author, "strong")).toEqual(["D-023"]);
  });

  it("a version written by the person counts even when they neither own nor hold a stake", () => {
    const snapshot = {
      decisions: [{ decision_id: "D-900", title: "New", team: "finance", status: "active", current_version: 2, owner_id: "P-04" }],
      versions: [
        { decision_id: "D-900", version: 1, kind: "created", text: "a", author_id: "P-04", created_at: "2026-12-01T00:00:00Z" },
        { decision_id: "D-900", version: 2, kind: "revised", text: "b", author_id: "P-02", created_at: "2026-12-02T00:00:00Z" },
      ],
    } as Pick<GraphSnapshot, "decisions" | "versions">;
    expect(relevance(snapshot, { kind: "person", personId: "P-02" }, {}).get("D-900")).toBe("light");
    expect(relevance(snapshot, { kind: "person", personId: "P-04" }, {}).get("D-900")).toBe("strong");
  });
});

describe("filter in the URL", () => {
  it("reads ?team= and ?person= by name or id, and ignores unknown values", () => {
    expect(filterFromSearch("?team=product")).toEqual({ kind: "team", team: "product" });
    expect(filterFromSearch("?person=elena-rossi")).toEqual({ kind: "person", personId: "P-02" });
    expect(filterFromSearch("?person=P-02")).toEqual({ kind: "person", personId: "P-02" });
    expect(filterFromSearch("?state=withdrawn")).toEqual({ kind: "state", state: "withdrawn" });
    expect(filterFromSearch("?state=pending")).toBeNull();
    expect(filterFromSearch("?team=legal")).toBeNull();
    expect(filterFromSearch("?person=nobody")).toBeNull();
    expect(filterFromSearch("")).toBeNull();
  });

  it("writes one filter key and keeps the other parameters", () => {
    expect(searchWithFilter("?fixture=ghosts&team=finance", { kind: "person", personId: "P-02" })).toBe(
      "?fixture=ghosts&person=elena-rossi",
    );
    expect(searchWithFilter("?person=elena-rossi", { kind: "team", team: "marketing" })).toBe("?team=marketing");
    expect(searchWithFilter("?team=marketing", { kind: "state", state: "active" })).toBe("?state=active");
    expect(searchWithFilter("?state=active", null)).toBe("");
  });
});

describe("view store", () => {
  let store: ReturnType<typeof createViewStore>;
  beforeEach(() => {
    store = createViewStore();
  });

  it("holds one filter at a time; picking the active one again clears it", () => {
    store.getState().toggleFilter({ kind: "team", team: "product" });
    store.getState().toggleFilter({ kind: "person", personId: "P-02" });
    expect(store.getState().filter).toEqual({ kind: "person", personId: "P-02" });
    store.getState().toggleFilter({ kind: "person", personId: "P-02" });
    expect(store.getState().filter).toBeNull();
  });

  it("keeps a short jump history, newest last, and pops back to where a jump came from", () => {
    const at = (n: number) => ({ decisionId: `D-${n}`, version: 1 });
    for (let i = 0; i < HISTORY_LIMIT + 3; i++) store.getState().pushJump(at(i), at(i + 1));
    expect(store.getState().history).toHaveLength(HISTORY_LIMIT);
    expect(store.getState().popJump()).toEqual(at(HISTORY_LIMIT + 2));
    store.getState().pushJump(at(1), at(1));
    expect(store.getState().history).toHaveLength(HISTORY_LIMIT - 1);
  });
});
