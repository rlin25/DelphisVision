// @vitest-environment jsdom
// DV-078 Done when: a recall-found ghost shows the match line; a fallback ghost says so; the belief
// block appears after consolidation.
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it } from "vitest";
import detailsJson from "../../fixtures/decisions.seed.json";
import ghostsJson from "../../fixtures/graph.ghosts.json";
import seedJson from "../../fixtures/graph.seed.json";
import type { DecisionDetail, Ghost, GraphSnapshot } from "../../lib/api/client";
import { DetailSourceProvider, type DetailSource } from "../../lib/detail";
import { graphStore, type GraphEvent } from "../../lib/store";
import { installReactFlowShims } from "../../test/dom";
import { DecisionGraph } from "../graph/DecisionGraph";
import { DecisionDrawer } from "../panels/DecisionDrawer";
import { beliefText, matchLine } from "./text";

const seed = seedJson as GraphSnapshot;
const withGhosts = ghostsJson as unknown as GraphSnapshot;
const details = detailsJson as unknown as Record<string, DecisionDetail>;
const base = { sandbox_id: "s-1", origin: "system", transaction_id: "t-1", ts: "2026-12-02T11:00:00Z" };

const ghost = (over: Partial<Ghost>): Ghost => ({
  ghost_id: "gh_test",
  kind: "revision",
  target_decision_id: "D-004",
  base_version: 3,
  message_id: "33333333-3333-3333-3333-333333333333",
  proposed_text: "Launch moves to March 24.",
  confidence: 0.78,
  status: "pending",
  expires_at: "2026-12-02T12:10:00Z",
  ...over,
});

beforeAll(() => installReactFlowShims());
beforeEach(() => graphStore.getState().reset());
afterEach(() => cleanup());

describe("match line wording", () => {
  it("names the recall match, the fallback, and says nothing without a source", () => {
    expect(matchLine(ghost({ candidate_source: "recall" }), 3)).toBe("Hindsight matched D-004 · 3 versions");
    expect(matchLine(ghost({ candidate_source: "recall" }), 1)).toBe("Hindsight matched D-004 · 1 version");
    expect(matchLine(ghost({ candidate_source: "all_active" }), 3)).toBe("Matched from all active decisions");
    expect(matchLine(ghost({ candidate_source: null }), 3)).toBeNull();
    const fresh = ghost({ kind: "new_decision", target_decision_id: null, base_version: null });
    expect(
      matchLine({ ...fresh, candidate_source: "recall", candidate_matches: [{ decision_id: "D-008", rank: 1 }] }, 0),
    ).toBe("Hindsight recalled 1 related decision, none revised");
  });

  it("drops the retain markers from the belief text", () => {
    expect(beliefText("[D-004 v4] Public launch moved to March 24.  [D-004 v3] Was Feb 24.")).toBe(
      "Public launch moved to March 24. Was Feb 24.",
    );
  });
});

describe("ghost node", () => {
  it("a recall-found ghost shows the match line; a fallback ghost says so", async () => {
    render(<DecisionGraph snapshot={withGhosts} selection={null} onSelectVersion={() => {}} />);
    const lines = (await screen.findAllByTestId("ghost-match-line")).map((n) => n.textContent);
    expect(lines).toContain("Hindsight matched D-004 · 3 versions");
    expect(lines).toContain("Matched from all active decisions"); // the new-decision fixture ghost
    const node = screen.getAllByTestId("ghost-match-line")[0].closest(".dv-ghost");
    expect(node?.getAttribute("aria-label")).toMatch(/Hindsight matched|Matched from all active/);
  });
});

describe("Hindsight's current belief", () => {
  /** D-004 from the seed fixture, then v4 approved: gathering until `consolidated`. */
  function source(state: { v4: boolean; consolidated: boolean }): DetailSource {
    return async (id) => {
      const detail = structuredClone(details[id]);
      if (id !== "D-004" || !state.v4) return detail;
      detail.decision.current_version = 4;
      detail.versions.push({ ...detail.versions[2], version: 4, text: "Public launch moves to March 24." });
      detail.evidence = [
        state.consolidated
          ? { version: 4, status: "ready", quotes: [], history: [], observation: "[D-004 v4] Public launch is March 24, moved from Feb 24." }
          : { version: 4, status: "gathering", quotes: [], history: [], observation: null },
        ...(detail.evidence ?? []),
      ];
      return detail;
    };
  }

  it("is absent without a belief, gathers while consolidating, and appears after consolidation", async () => {
    act(() => void graphStore.getState().loadSnapshot(seed));
    const state = { v4: false, consolidated: false };
    render(
      <DetailSourceProvider source={source(state)}>
        <DecisionDrawer />
      </DetailSourceProvider>,
    );
    act(() => graphStore.getState().select("D-004"));
    await waitFor(() => expect(screen.getByTestId("people-panel")).toBeTruthy());
    expect(screen.queryByTestId("hindsight-belief")).toBeNull(); // the seed fixture has no belief

    state.v4 = true;
    act(() => {
      graphStore.getState().receive({
        ...base, event_id: "1-0", version_counter: 1, type: "decision.revised", caused_by_visitor: true,
        payload: { decision_id: "D-004", version: 4, previous_version: 3, text: "Public launch moves to March 24.", ghost_id: "gh_x" },
      } as GraphEvent);
    });
    await waitFor(() => expect(screen.getByTestId("hindsight-belief")).toBeTruthy());
    const block = within(screen.getByTestId("hindsight-belief"));
    expect(block.getByText(/Hindsight is consolidating/)).toBeTruthy();
    expect(screen.getByTestId("hindsight-belief").getAttribute("aria-busy")).toBe("true");

    state.consolidated = true;
    act(() => {
      graphStore.getState().receive({
        ...base, event_id: "2-0", version_counter: 2, type: "evidence.ready",
        payload: { decision_id: "D-004", quotes: [], reconciled: true },
      } as GraphEvent);
    });
    await waitFor(() =>
      expect(screen.getByTestId("hindsight-belief-text").textContent).toBe("Public launch is March 24, moved from Feb 24."),
    );
    expect(within(screen.getByTestId("hindsight-belief")).getByText("Hindsight")).toBeTruthy();
    expect(screen.getByTestId("hindsight-belief").getAttribute("aria-busy")).toBe("false");
  });
});
