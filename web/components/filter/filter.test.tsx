// @vitest-environment jsdom
// Highlight by team or person, and Provenance jumps with a way back, on the real GraphPanel and
// drawer in fixture mode (the seed snapshot and the seed decision details).
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { installReactFlowShims } from "../../test/dom";

vi.stubEnv("NEXT_PUBLIC_DV_FIXTURE", "1");
const { GraphPanel } = await import("../graph/GraphPanel");
const { DecisionDrawer } = await import("../panels/DecisionDrawer");
const { graphStore } = await import("../../lib/store");
const { viewStore } = await import("../../lib/view");

beforeAll(() => installReactFlowShims());
beforeEach(() => {
  graphStore.getState().reset();
  viewStore.getState().reset();
  window.history.replaceState(null, "", "/delphisvision");
});
afterEach(() => cleanup());

async function renderApp() {
  const utils = render(
    <>
      <GraphPanel />
      <DecisionDrawer />
    </>,
  );
  await waitFor(() => expect(document.querySelectorAll(".react-flow__node-version").length).toBeGreaterThan(20));
  return utils;
}

/** Decision ids of version nodes with `cls`, deduplicated and sorted. */
function nodesWith(cls: string): string[] {
  const ids = [...document.querySelectorAll<HTMLElement>(`.react-flow__node-version.${cls}`)].map(
    (el) => el.dataset.id!.split("@")[0],
  );
  return [...new Set(ids)].sort();
}

const bar = () => within(screen.getByTestId("filter-bar"));
const desktopChip = (name: string) => within(bar().getByRole("toolbar")).getByRole("button", { name: new RegExp(name) });

describe("highlight by team or person", () => {
  it("a team chip lights its lane, dims the rest, and goes into the URL", async () => {
    await renderApp();
    expect(nodesWith("dv-dim")).toEqual([]);
    fireEvent.click(desktopChip("^Product$"));
    expect(desktopChip("^Product$").getAttribute("aria-pressed")).toBe("true");
    await waitFor(() => expect(nodesWith("dv-match--strong")).toContain("D-004"));
    expect(nodesWith("dv-dim")).toContain("D-001");
    expect(nodesWith("dv-match--light")).toEqual([]);
    expect(window.location.search).toBe("?team=product");
    expect(window.location.pathname).toBe("/delphisvision");
  });

  it("a person chip replaces the team: owned strong, stakeholder light; Clear turns it off", async () => {
    await renderApp();
    fireEvent.click(desktopChip("^Product$"));
    fireEvent.click(desktopChip("Elena Rossi"));
    expect(desktopChip("^Product$").getAttribute("aria-pressed")).toBe("false");
    await waitFor(() => expect(nodesWith("dv-match--light")).toContain("D-007"));
    expect(nodesWith("dv-match--strong")).toContain("D-004");
    expect(nodesWith("dv-dim")).toContain("D-005");
    expect(window.location.search).toBe("?person=elena-rossi");

    fireEvent.click(within(bar().getByRole("toolbar")).getByRole("button", { name: "Clear" }));
    await waitFor(() => expect(nodesWith("dv-dim")).toEqual([]));
    expect(window.location.search).toBe("");
  });

  it("restores the filter from the URL on load", async () => {
    window.history.replaceState(null, "", "/delphisvision?person=marcus-webb&fixture=ghosts");
    await renderApp();
    expect(viewStore.getState().filter).toEqual({ kind: "person", personId: "P-03" });
    expect(window.location.search).toContain("fixture=ghosts");
  });

  it("clicking a lane label picks that team; clicking it again clears", async () => {
    await renderApp();
    const graph = within(screen.getByTestId("decision-graph"));
    fireEvent.click(graph.getByRole("button", { name: "Finance" }));
    expect(viewStore.getState().filter).toEqual({ kind: "team", team: "finance" });
    expect(desktopChip("^Finance$").getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(graph.getByRole("button", { name: "Finance", pressed: true }));
    expect(viewStore.getState().filter).toBeNull();
  });

  it("a name in the People panel highlights that person", async () => {
    await renderApp();
    act(() => graphStore.getState().select("D-004"));
    const people = within(screen.getByTestId("people-panel"));
    fireEvent.click(await people.findByRole("button", { name: "Elena Rossi" }));
    expect(viewStore.getState().filter).toEqual({ kind: "person", personId: "P-02" });
  });
});

describe("team tags in the drawer", () => {
  it("the decision's tag and every person's tag apply that team; the active one clears", async () => {
    await renderApp();
    act(() => graphStore.getState().select("D-003"));
    const drawer = within(screen.getByTestId("decision-drawer"));
    const people = within(screen.getByTestId("people-panel"));
    // D-003: Finance, owner Sam Ito (Finance), stakeholder Marcus Webb (Engineering).
    fireEvent.click(await people.findByRole("button", { name: "Engineering" }));
    expect(viewStore.getState().filter).toEqual({ kind: "team", team: "engineering" });
    expect(window.location.search).toBe("?team=engineering");
    await waitFor(() => expect(nodesWith("dv-match--strong")).toContain("D-001"));

    const financeTags = drawer.getAllByRole("button", { name: "Finance" });
    expect(financeTags.length).toBe(2); // the decision's tag and Sam Ito's
    for (const tag of financeTags) {
      fireEvent.click(tag);
      expect(viewStore.getState().filter).toEqual({ kind: "team", team: "finance" });
      expect(drawer.getAllByRole("button", { name: "Finance", pressed: true })).toHaveLength(2);
      fireEvent.click(tag);
      expect(viewStore.getState().filter).toBeNull();
    }
  });
});

describe("role highlight", () => {
  it("a person's role lights only the decisions where they hold it", async () => {
    await renderApp();
    act(() => graphStore.getState().select("D-004"));
    const people = within(screen.getByTestId("people-panel"));
    // On D-004 Elena is the owner and Marcus a stakeholder.
    const owner = await people.findByRole("button", { name: "Owner" });
    fireEvent.click(owner);
    expect(viewStore.getState().filter).toEqual({ kind: "person", personId: "P-02", role: "owner" });
    expect(window.location.search).toBe("?person=elena-rossi&role=owner");
    await waitFor(() => expect(nodesWith("dv-match--strong")).toEqual(["D-002", "D-004", "D-010", "D-015", "D-018", "D-024"]));
    expect(nodesWith("dv-match--light")).toEqual([]);
    expect(nodesWith("dv-dim")).toContain("D-007"); // Elena is only a stakeholder there
    expect(desktopChip("Elena Rossi").getAttribute("aria-pressed")).toBe("false");
    expect(within(bar().getByRole("toolbar")).getByText("Elena Rossi as owner")).toBeTruthy();

    const marcus = people.getByRole("button", { name: "Marcus Webb" }).closest("li")!;
    fireEvent.click(within(marcus).getByRole("button", { name: "Stakeholder" }));
    expect(viewStore.getState().filter).toEqual({ kind: "person", personId: "P-03", role: "stakeholder" });
    await waitFor(() => expect(nodesWith("dv-match--strong")).toContain("D-002"));
    expect(nodesWith("dv-match--strong")).not.toContain("D-001"); // Marcus owns D-001

    fireEvent.click(within(marcus).getByRole("button", { name: "Stakeholder", pressed: true }));
    expect(viewStore.getState().filter).toBeNull();
  });

  it("restores a role filter from the URL", async () => {
    window.history.replaceState(null, "", "/delphisvision?person=marcus-webb&role=stakeholder");
    await renderApp();
    expect(viewStore.getState().filter).toEqual({ kind: "person", personId: "P-03", role: "stakeholder" });
  });
});

describe("status highlight", () => {
  it("the drawer's state tag lights every version in that state; the URL carries it", async () => {
    await renderApp();
    act(() => graphStore.getState().select("D-004"));
    const tag = within(screen.getByTestId("decision-drawer")).getByRole("button", { name: /^Active · v3$/ });
    fireEvent.click(tag);
    expect(viewStore.getState().filter).toEqual({ kind: "state", state: "active" });
    expect(window.location.search).toBe("?state=active");
    await waitFor(() => expect(document.querySelector('.react-flow__node[data-id="D-004@v3"]')!.classList).toContain("dv-match--strong"));
    // Older versions of the same decision are superseded, so they dim.
    expect(document.querySelector('.react-flow__node[data-id="D-004@v1"]')!.classList).toContain("dv-dim");
    expect(desktopChip("^Active$").getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(tag);
    expect(viewStore.getState().filter).toBeNull();
  });

  it("a decision another one replaced reads Superseded in the drawer, as in the graph", async () => {
    await renderApp();
    act(() => graphStore.getState().select("D-003"));
    fireEvent.click(within(screen.getByTestId("decision-drawer")).getByRole("button", { name: /^Superseded · v1$/ }));
    await waitFor(() => expect(document.querySelector('.react-flow__node[data-id="D-003@v1"]')!.classList).toContain("dv-match--strong"));
    expect(document.querySelector('.react-flow__node[data-id="D-001@v1"]')!.classList).toContain("dv-dim");
  });
});

describe("phone filter sheet", () => {
  it("the Filter button opens a sheet with every chip; Done closes it", async () => {
    await renderApp();
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.click(bar().getByRole("button", { name: "Filter" }));
    const sheet = within(screen.getByRole("dialog", { name: /Highlight by team, person or status/ }));
    expect(sheet.getAllByRole("button", { pressed: false })).toHaveLength(4 + 7 + 3);
    fireEvent.click(sheet.getByRole("button", { name: /Elena Rossi/ }));
    expect(viewStore.getState().filter).toEqual({ kind: "person", personId: "P-02" });
    expect(bar().getByText("Elena Rossi", { selector: "span" })).toBeTruthy();
    fireEvent.click(sheet.getByRole("button", { name: "Done" }));
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});

describe("Provenance jumps", () => {
  it("a related decision selects it, focuses the graph on it, and offers a way back", async () => {
    await renderApp();
    act(() => graphStore.getState().select("D-016"));
    const provenance = within(screen.getByTestId("provenance-panel"));
    fireEvent.click(provenance.getByRole("button", { name: /Billing vendor \(D-003\)/ }));

    const state = graphStore.getState();
    expect(state.selection).toEqual({ decisionId: "D-003", version: state.decisions["D-003"].current_version });
    expect(state.focus).toMatchObject({ decisionId: "D-003", nav: true });
    expect(screen.getByTestId("decision-drawer").dataset.decisionId).toBe("D-003");

    const back = screen.getByTestId("back-link");
    expect(back.textContent).toMatch(/← Back to Billing vendor switch \(D-016 v1\)/);
    fireEvent.click(back);
    expect(graphStore.getState().selection?.decisionId).toBe("D-016");
    expect(screen.queryByTestId("back-link")).toBeNull();
  });

  it("the back link disappears once something else is selected another way", async () => {
    await renderApp();
    act(() => graphStore.getState().select("D-016"));
    fireEvent.click(within(screen.getByTestId("provenance-panel")).getByRole("button", { name: /\(D-003\)/ }));
    expect(screen.getByTestId("back-link")).toBeTruthy();
    act(() => graphStore.getState().select("D-001"));
    expect(screen.queryByTestId("back-link")).toBeNull();
  });
});
