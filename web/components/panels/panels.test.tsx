// @vitest-environment jsdom
// DV-063 Done when: selecting any node updates all four panels (timeline, evidence, people,
// supersession chain, now the provenance chain of DV-067), all from the one graph store.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it } from "vitest";
import detailsJson from "../../fixtures/decisions.seed.json";
import seedJson from "../../fixtures/graph.seed.json";
import type { DecisionDetail, GraphSnapshot } from "../../lib/api/client";
import { DetailSourceProvider, type DetailSource } from "../../lib/detail";
import { graphStore, useGraphActions, useGraphSnapshot, useSelection, type GraphEvent } from "../../lib/store";
import { installReactFlowShims } from "../../test/dom";
import { DecisionGraph } from "../graph/DecisionGraph";
import { DecisionDrawer } from "./DecisionDrawer";
import { TimelinePanel } from "./TimelinePanel";

const seed = seedJson as GraphSnapshot;
const details = detailsJson as unknown as Record<string, DecisionDetail>;
const NOW = Date.parse("2026-12-02T12:00:00Z");
const PANELS = ["timeline-panel", "evidence-panel", "people-panel", "provenance-panel"] as const;

const fixtureSource: DetailSource = async (id) => structuredClone(details[id]);

function Graph() {
  const snapshot = useGraphSnapshot();
  const selection = useSelection();
  const { select } = useGraphActions();
  return snapshot ? <DecisionGraph snapshot={snapshot} selection={selection} onSelectVersion={select} /> : null;
}

function App({ source = fixtureSource, graph = true }: { source?: DetailSource; graph?: boolean }) {
  return (
    <DetailSourceProvider source={source}>
      {graph && <Graph />}
      <DecisionDrawer />
      <TimelinePanel now={NOW} />
    </DetailSourceProvider>
  );
}

const panel = (id: (typeof PANELS)[number]) => screen.getByTestId(id);

/** All four panels show `decisionId` at `version`, with its own content in each. */
async function expectPanelsShow(decisionId: string, version: number) {
  const detail = details[decisionId];
  const title = detail.decision.title;
  for (const id of PANELS) expect(panel(id).dataset.decisionId).toBe(decisionId);
  // Timeline: one dot per version, the selected one current.
  const timeline = within(panel("timeline-panel"));
  expect(timeline.getByText(new RegExp(`Timeline · ${title.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`))).toBeTruthy();
  expect(timeline.getAllByRole("button")).toHaveLength(detail.versions.length);
  expect(timeline.getByRole("button", { current: true }).getAttribute("aria-label")).toMatch(`Version ${version},`);
  // Supersession chain: every version, newest first, the selected one current.
  const chain = within(panel("provenance-panel"));
  const links = chain.getAllByRole("listitem").filter((li) => li.parentElement?.tagName === "OL");
  expect(links.map((li) => li.textContent?.match(/^v(\d+)/)?.[1])).toEqual(
    detail.versions.map((v) => String(v.version)).reverse(),
  );
  expect(chain.getByRole("button", { current: true }).textContent).toMatch(new RegExp(`^v${version} `));
  // Evidence: the selected version's quote. People: the decision's people.
  await waitFor(() => {
    const quote = detail.versions.find((v) => v.version === version)?.source_quote;
    if (quote) expect(within(panel("evidence-panel")).getByText(quote)).toBeTruthy();
    for (const p of detail.people ?? []) expect(within(panel("people-panel")).getByText(p.name)).toBeTruthy();
  });
}

beforeAll(() => installReactFlowShims());
beforeEach(() => {
  graphStore.getState().reset();
  act(() => void graphStore.getState().loadSnapshot(seed));
});
afterEach(() => cleanup());

describe("synced panels", () => {
  it("shows an empty drawer and timeline until something is selected", () => {
    render(<App graph={false} />);
    expect(screen.getByText(/Select a decision in the graph/)).toBeTruthy();
    expect(screen.getByText(/Select a decision to see its versions/)).toBeTruthy();
    for (const id of PANELS.slice(1)) expect(screen.queryByTestId(id)).toBeNull();
  });

  it("clicking any version node in the graph updates all four panels", async () => {
    render(<App />);
    const graph = await screen.findByTestId("decision-graph");
    const nodes = await waitFor(() => {
      const found = graph.querySelectorAll<HTMLElement>(".react-flow__node-version");
      expect(found.length).toBe(seed.versions.length);
      return [...found];
    });
    for (const node of nodes) {
      const [decisionId, v] = node.dataset.id!.split("@v");
      fireEvent.click(node);
      expect(graphStore.getState().selection).toEqual({ decisionId, version: Number(v) });
      await expectPanelsShow(decisionId, Number(v));
      expect(node.classList.contains("selected")).toBe(true);
    }
  }, 30_000);

  it("the chain and the timeline select versions too, and every panel follows", async () => {
    render(<App graph={false} />);
    act(() => graphStore.getState().select("D-004"));
    await expectPanelsShow("D-004", 3);

    fireEvent.click(within(panel("provenance-panel")).getByText(/^v1$/).closest("button")!);
    await expectPanelsShow("D-004", 1);

    fireEvent.click(within(panel("timeline-panel")).getByRole("button", { name: /Version 2,/ }));
    await expectPanelsShow("D-004", 2);
  });

  it("follows a supersedes link to the other decision", async () => {
    const edge = seed.edges.find((e) => e.kind === "supersedes")!;
    render(<App graph={false} />);
    act(() => graphStore.getState().select(edge.to));
    fireEvent.click(within(panel("provenance-panel")).getByRole("button", { name: new RegExp(edge.from) }));
    const current = details[edge.from].decision.current_version;
    await expectPanelsShow(edge.from, current);
  });

  it("a version that arrives by event shows gathering evidence, then the evidence.ready quotes", async () => {
    render(<App graph={false} />);
    act(() => graphStore.getState().select("D-004"));
    await expectPanelsShow("D-004", 3);

    const base = { sandbox_id: "s-1", origin: "system", transaction_id: "t-1", ts: "2026-12-02T11:00:00Z" };
    act(() => {
      graphStore.getState().receive({
        ...base,
        event_id: "1-0",
        version_counter: 1,
        type: "decision.revised",
        caused_by_visitor: true,
        payload: { decision_id: "D-004", version: 4, previous_version: 3, text: "Public launch moves to March 24.", ghost_id: "G-1" },
      } as GraphEvent);
    });
    for (const id of PANELS) expect(panel(id).dataset.decisionId).toBe("D-004");
    await waitFor(() => expect(within(panel("evidence-panel")).getByText("gathering evidence")).toBeTruthy());
    expect(within(panel("timeline-panel")).getByRole("button", { current: true }).getAttribute("aria-label")).toMatch(/Version 4,/);

    act(() => {
      graphStore.getState().receive({
        ...base,
        event_id: "2-0",
        version_counter: 2,
        type: "evidence.ready",
        payload: { decision_id: "D-004", quotes: [{ text: "Push it a month.", source_message_id: "abcdef12-0000" }] },
      } as GraphEvent);
    });
    expect(within(panel("evidence-panel")).getByText("Push it a month.")).toBeTruthy();
    expect(within(panel("evidence-panel")).getByText(/message abcdef12/)).toBeTruthy();
  });

  it("says evidence and people are unavailable when the detail request fails", async () => {
    render(<App graph={false} source={async () => Promise.reject(new Error("503"))} />);
    act(() => graphStore.getState().select("D-001"));
    await waitFor(() => expect(screen.getByText("Evidence unavailable.")).toBeTruthy());
    expect(screen.getByText("People unavailable.")).toBeTruthy();
    expect(panel("timeline-panel").dataset.decisionId).toBe("D-001");
  });
});
