// @vitest-environment jsdom
// DV-064 Done when: matches ACCEPTANCE.md Script B step 4. An approval from Slack (not the
// visitor's own) makes version 4 solid in the graph; the view follows only when nothing else is
// selected; a selected decision stays put and the "new version available" badge appears.
// The visitor's own approval (caused_by_visitor) jumps the selection.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it } from "vitest";
import detailsJson from "../../fixtures/decisions.seed.json";
import seedJson from "../../fixtures/graph.seed.json";
import type { DecisionDetail, GraphSnapshot } from "../../lib/api/client";
import { DetailSourceProvider, type DetailSource } from "../../lib/detail";
import {
  graphStore,
  useGraphActions,
  useGraphFocus,
  useGraphSnapshot,
  useSelection,
  type GraphEvent,
} from "../../lib/store";
import { installReactFlowShims } from "../../test/dom";
import { DecisionGraph } from "../graph/DecisionGraph";
import { DecisionDrawer } from "./DecisionDrawer";
import { NewVersionBadge } from "./NewVersionBadge";
import { TimelinePanel } from "./TimelinePanel";

const seed = seedJson as GraphSnapshot;
const details = detailsJson as unknown as Record<string, DecisionDetail>;
const source: DetailSource = async (id) => structuredClone(details[id]);
const PANELS = ["timeline-panel", "evidence-panel", "people-panel", "supersession-panel"];
let counter = 0;

function Graph() {
  const snapshot = useGraphSnapshot();
  const selection = useSelection();
  const focus = useGraphFocus();
  const { select } = useGraphActions();
  return snapshot ? <DecisionGraph snapshot={snapshot} selection={selection} focus={focus} onSelectVersion={select} /> : null;
}

function App() {
  return (
    <DetailSourceProvider source={source}>
      <Graph />
      <DecisionDrawer badge={<NewVersionBadge />} />
      <TimelinePanel now={Date.parse("2026-12-02T12:00:00Z")} />
    </DetailSourceProvider>
  );
}

/** "Approve" in Slack (or, with caused_by_visitor, in this browser): D-004 becomes version 4. */
function approveLaunchV4(causedByVisitor = false, version = 4) {
  counter += 1;
  act(() => {
    graphStore.getState().receive({
      event_id: `${counter}-0`,
      sandbox_id: "s-1",
      type: "decision.revised",
      version_counter: counter,
      origin: causedByVisitor ? "system" : "external",
      transaction_id: "00000000-0000-0000-0000-000000000001",
      ts: "2026-12-02T11:00:00Z",
      ...(causedByVisitor ? { caused_by_visitor: true } : {}),
      payload: {
        decision_id: "D-004",
        version,
        previous_version: version - 1,
        text: "Public launch moves to March 24.",
        ghost_id: `G-${version}`,
      },
    } as GraphEvent);
  });
}

const panelsShow = (decisionId: string) => PANELS.map((id) => screen.getByTestId(id).dataset.decisionId === decisionId);
const node = (id: string) => screen.getByTestId("decision-graph").querySelector<HTMLElement>(`[data-id="${id}"]`);
const select = (id: string) => act(() => graphStore.getState().select(id));

beforeAll(() => installReactFlowShims());
beforeEach(async () => {
  counter = 0;
  graphStore.getState().reset();
  act(() => void graphStore.getState().loadSnapshot(seed));
  render(<App />);
  await waitFor(() => expect(node("D-004@v3")).toBeTruthy());
});
afterEach(() => cleanup());

describe("Script B step 4: approval from Slack", () => {
  it("another decision selected: it stays put and the badge offers the new version", async () => {
    select("D-001");
    approveLaunchV4();

    // The graph shows version 4 as a solid, active node; v3 is superseded.
    await waitFor(() => expect(node("D-004@v4")).toBeTruthy());
    expect(node("D-004@v4")!.querySelector(".dv-node--active")).toBeTruthy();
    expect(node("D-004@v3")!.querySelector(".dv-node--superseded")).toBeTruthy();

    // Selection and every panel stay on D-001; the badge names the new version.
    expect(graphStore.getState().selection).toEqual({ decisionId: "D-001", version: 1 });
    expect(panelsShow("D-001")).toEqual([true, true, true, true]);
    expect(node("D-001@v1")!.classList.contains("selected")).toBe(true);
    const badge = screen.getByTestId("new-version-badge");
    expect(badge.textContent).toMatch(/New version available: Public launch date v4/);
    expect(graphStore.getState().focus).toBeNull();

    // Show follows it: selection, panels and graph move to D-004 v4, the badge goes away.
    fireEvent.click(within(badge).getByRole("button", { name: "Show" }));
    expect(graphStore.getState().selection).toEqual({ decisionId: "D-004", version: 4 });
    expect(panelsShow("D-004")).toEqual([true, true, true, true]);
    expect(graphStore.getState().focus).toMatchObject({ decisionId: "D-004", version: 4 });
    expect(screen.queryByTestId("new-version-badge")).toBeNull();
    await waitFor(() => expect(within(screen.getByTestId("evidence-panel")).getByText("gathering evidence")).toBeTruthy());
  });

  it("the same decision selected: it stays on the version on screen, with the badge", () => {
    select("D-004");
    approveLaunchV4();
    expect(graphStore.getState().selection).toEqual({ decisionId: "D-004", version: 3 });
    expect(within(screen.getByTestId("timeline-panel")).getByRole("button", { current: true }).getAttribute("aria-label")).toMatch(/Version 3,/);
    expect(screen.getByTestId("new-version-badge").dataset.version).toBe("4");
  });

  it("nothing selected: the view follows to version 4 and nothing is selected", async () => {
    approveLaunchV4();
    expect(graphStore.getState().selection).toBeNull();
    expect(screen.queryByTestId("new-version-badge")).toBeNull();
    expect(graphStore.getState().focus).toEqual({ decisionId: "D-004", version: 4, seq: 1 });
    await waitFor(() => expect(node("D-004@v4")).toBeTruthy());
  });

  it("dismiss hides the badge and leaves the selection alone", () => {
    select("D-001");
    approveLaunchV4();
    fireEvent.click(screen.getByRole("button", { name: "Dismiss new version notice" }));
    expect(screen.queryByTestId("new-version-badge")).toBeNull();
    expect(graphStore.getState().selection).toEqual({ decisionId: "D-001", version: 1 });
  });

  it("a later version replaces the badge's offer", () => {
    select("D-001");
    approveLaunchV4();
    approveLaunchV4(false, 5);
    expect(screen.getByTestId("new-version-badge").dataset.version).toBe("5");
  });

  it("selecting the new version by hand answers the badge", () => {
    select("D-001");
    approveLaunchV4();
    act(() => graphStore.getState().select("D-004", 4));
    expect(screen.queryByTestId("new-version-badge")).toBeNull();
  });
});

describe("the visitor's own approval (caused_by_visitor)", () => {
  it("jumps the selection to the new version from another decision, with no badge", () => {
    select("D-001");
    approveLaunchV4(true);
    expect(graphStore.getState().selection).toEqual({ decisionId: "D-004", version: 4 });
    expect(panelsShow("D-004")).toEqual([true, true, true, true]);
    expect(screen.queryByTestId("new-version-badge")).toBeNull();
    expect(graphStore.getState().focus).toMatchObject({ decisionId: "D-004", version: 4 });
  });
});
