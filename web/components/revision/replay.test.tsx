// @vitest-environment jsdom
// DV-069 Done when: Replay costs no API calls (no fetch, no EventSource, the graph store is left
// untouched), the sequence runs for about 3.6 s across graph and panels, and reduced motion is
// instant (no phase class or flash is ever shown).
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import seedJson from "../../fixtures/graph.seed.json";
import type { GraphSnapshot } from "../../lib/api/client";
import { revisionSequence, useRevisionSequence, useSequenceRun } from "../../lib/revision";
import { graphStore, useGraphSnapshot } from "../../lib/store";
import { installReactFlowShims } from "../../test/dom";
import { DecisionGraph, withSequence } from "../graph/DecisionGraph";
import { Workspace } from "../panels/Workspace";
import { AppHeader } from "../shell/AppHeader";
import { ReplayButton } from "./ReplayButton";

const seed = seedJson as GraphSnapshot;

function Graph() {
  useRevisionSequence();
  const snapshot = useGraphSnapshot();
  const run = useSequenceRun();
  const sequence = run ? { ...run.target, phase: run.phase } : null;
  return snapshot ? <DecisionGraph snapshot={snapshot} sequence={sequence} /> : null;
}

function App() {
  return (
    <>
      <AppHeader replay={<ReplayButton />} />
      <Workspace chat={<p>chat</p>} graph={<Graph />} drawer={<p>drawer</p>} timeline={<p>timeline</p>} />
    </>
  );
}

const node = (id: string) => screen.getByTestId("decision-graph").querySelector<HTMLElement>(`[data-id="${id}"]`);
const flashing = () =>
  ["chat", "drawer", "timeline"].map((slot) => document.querySelector(`[data-slot="${slot}"]`)!.hasAttribute("data-revision-flash"));

let reduced = false;
let fetchSpy: ReturnType<typeof vi.fn>;
let eventSourceSpy: ReturnType<typeof vi.fn>;

beforeAll(() => installReactFlowShims());
beforeEach(async () => {
  reduced = false;
  vi.stubGlobal("matchMedia", (query: string) => ({ matches: reduced && query.includes("reduce"), media: query }));
  fetchSpy = vi.fn(() => Promise.reject(new Error("no network in Replay")));
  eventSourceSpy = vi.fn();
  vi.stubGlobal("fetch", fetchSpy);
  vi.stubGlobal("EventSource", eventSourceSpy);
  graphStore.getState().reset();
  act(() => void graphStore.getState().loadSnapshot(seed));
  render(<App />);
  await waitFor(() => expect(node("D-004@v3")).toBeTruthy());
  vi.useFakeTimers();
});
afterEach(() => {
  revisionSequence.cut();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  cleanup();
});

describe("Replay", () => {
  it("re-runs the last revision in 3.6 s from stored data, with no API call", () => {
    const before = graphStore.getState();
    const button = screen.getByRole("button", { name: /Replay/ });
    expect(button).toHaveProperty("disabled", false);
    fireEvent.click(button);

    // Step 1: with no session revision, the pinned D-004 v3 (the launch-date story) shows as a ghost.
    expect(node("D-004@v3")!.classList.contains("dv-seq--ghost")).toBe(true);
    expect(node("D-004@v2")!.classList.contains("dv-seq-prev")).toBe(true);
    expect(button.getAttribute("aria-busy")).toBe("true");

    act(() => void vi.advanceTimersByTime(900));
    expect(node("D-004@v3")!.classList.contains("dv-seq--approve")).toBe(true);
    act(() => void vi.advanceTimersByTime(400));
    expect(node("D-004@v3")!.classList.contains("dv-seq--settle")).toBe(true);
    expect(flashing()).toEqual([false, false, false]);
    act(() => void vi.advanceTimersByTime(1400));
    expect(flashing()).toEqual([true, true, true]);
    act(() => void vi.advanceTimersByTime(899));
    expect(flashing()).toEqual([true, true, true]);
    act(() => void vi.advanceTimersByTime(1));

    // Over at 3.6 s: plain final state, no phase classes, no flash.
    expect(node("D-004@v3")!.className).not.toMatch(/dv-seq/);
    expect(flashing()).toEqual([false, false, false]);
    expect(button.hasAttribute("aria-busy")).toBe(false);

    // No network, no chat, and the graph data never changed.
    expect(fetchSpy).not.toHaveBeenCalled();
    expect(eventSourceSpy).not.toHaveBeenCalled();
    expect(graphStore.getState()).toBe(before);
  });

  it("reduced motion: Replay is instant and shows the final state at once", () => {
    reduced = true;
    fireEvent.click(screen.getByRole("button", { name: /Replay/ }));
    expect(node("D-004@v3")!.className).not.toMatch(/dv-seq/);
    expect(flashing()).toEqual([false, false, false]);
    expect(vi.getTimerCount()).toBe(0);
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it("is disabled when stored data holds no revision", () => {
    act(() =>
      void graphStore.getState().loadSnapshot({
        ...seed,
        versions: seed.versions.filter((v) => v.version === 1),
      }),
    );
    expect(screen.getByRole("button", { name: /Replay/ })).toHaveProperty("disabled", true);
  });
});

describe("withSequence", () => {
  it("marks the animated version, its predecessor while the ghost holds, and the chain edge", () => {
    const flow = {
      nodes: ["D-021@v1", "D-021@v2", "D-001@v1"].map((id) => ({ id, position: { x: 0, y: 0 }, data: {} })),
      edges: [
        { id: "chain:D-021:1-2", source: "D-021@v1", target: "D-021@v2", className: "dv-edge dv-edge--chain" },
        { id: "relates", source: "D-001@v1", target: "D-021@v2", className: "dv-edge" },
      ],
    };
    const ghost = withSequence(flow, { decisionId: "D-021", version: 2, previousVersion: 1, phase: "ghost" });
    expect(ghost.nodes.map((n) => n.className)).toEqual(["dv-seq-prev", "dv-seq dv-seq--ghost", undefined]);
    expect(ghost.edges.map((e) => e.className)).toEqual(["dv-edge dv-edge--chain dv-seq-edge--ghost", "dv-edge"]);
    const settle = withSequence(flow, { decisionId: "D-021", version: 2, previousVersion: 1, phase: "settle" });
    expect(settle.nodes[0].className).toBeUndefined();
    expect(settle.edges[0].className).toMatch(/dv-seq-edge--settle$/);
    expect(withSequence(flow, null)).toBe(flow);
  });
});
