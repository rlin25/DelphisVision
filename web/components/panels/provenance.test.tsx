// @vitest-environment jsdom
// DV-067 Done when: the provenance panel shows quotes with source message references. Also: the
// chain is built from the Postgres versions, Hindsight history shows when present, a version whose
// evidence is still out reads "gathering", evidence.unavailable ends that live, and a version that
// failed reconciliation carries a flag.
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import detailsJson from "../../fixtures/decisions.seed.json";
import seedJson from "../../fixtures/graph.seed.json";
import type { DecisionDetail, GraphSnapshot } from "../../lib/api/client";
import { DetailSourceProvider, type DetailSource } from "../../lib/detail";
import { graphStore, type EventType, type GraphEvent, type PayloadByType } from "../../lib/store";
import { DecisionDrawer } from "./DecisionDrawer";

const details = detailsJson as unknown as Record<string, DecisionDetail>;
const MSG_V3 = "4c1f6a2e-0d8b-4a8e-9d55-2f0f2b7c1a10";
const MSG_OTHER = "9a3e2c55-1f0b-4d7e-8a4c-3b2d1e0f9a87";
const MSG_V4 = "abcdef12-3456-4789-8abc-def012345678";
const V3_QUOTE = "Security review needs another two weeks. Feb 24 it is, and I mean it this time.";

/** The seed with D-004 v3 coming from a chat message (as an approved revision would). */
function snapshot(): GraphSnapshot {
  const seed = structuredClone(seedJson) as GraphSnapshot;
  for (const v of seed.versions) if (v.decision_id === "D-004" && v.version === 3) v.source_message_id = MSG_V3;
  return seed;
}

/** GET /decisions/D-004 with v3's evidence ready from Hindsight, as `edit` changes it. */
function detailWith(edit: (d: DecisionDetail) => void = () => {}): DetailSource {
  return async (id) => {
    const d = structuredClone(details[id]);
    if (id === "D-004") {
      const v3 = d.versions.find((v) => v.version === 3)!;
      v3.source_message_id = MSG_V3;
      d.evidence = d.evidence?.map((e) =>
        e.version === 3
          ? {
              ...e,
              reconciled: true,
              quotes: [
                { text: V3_QUOTE, source_message_id: MSG_V3 },
                { text: "Marketing can live with the 24th.", source_message_id: MSG_OTHER },
              ],
            }
          : e,
      );
      edit(d);
    }
    return d;
  };
}

function renderDrawer(source: DetailSource = detailWith()) {
  render(
    <DetailSourceProvider source={source}>
      <DecisionDrawer />
    </DetailSourceProvider>,
  );
  act(() => graphStore.getState().select("D-004"));
}

const provenance = () => within(screen.getByTestId("provenance-panel"));
const link = (version: number) =>
  within(screen.getByTestId("provenance-panel").querySelector<HTMLElement>(`li[data-version="${version}"]`)!);

let seq = 0;
function send<T extends EventType>(type: T, payload: PayloadByType[T]) {
  seq += 1;
  act(() => {
    graphStore.getState().receive({
      event_id: `${seq}-0`,
      sandbox_id: "s-1",
      type,
      version_counter: seq,
      origin: "system",
      transaction_id: "9a3e2c55-1f0b-4d7e-8a4c-3b2d1e0f9a87",
      ts: "2026-12-02T11:00:00Z",
      payload,
    } as GraphEvent);
  });
}

function reviseD004() {
  send("decision.revised", {
    decision_id: "D-004",
    version: 4,
    previous_version: 3,
    text: "Public launch moves to March 24.",
    ghost_id: "gh_abcdefghijkl",
    source_message_id: MSG_V4,
  });
}

beforeEach(() => {
  seq = 0;
  graphStore.getState().reset();
  act(() => void graphStore.getState().loadSnapshot(snapshot()));
});
afterEach(() => cleanup());

describe("provenance panel", () => {
  it("shows every Postgres version newest first, each quote with its speaker and source message", async () => {
    renderDrawer();
    await waitFor(() => expect(link(3).getByText("Marketing can live with the 24th.")).toBeTruthy());
    const order = [...screen.getByTestId("provenance-panel").querySelectorAll("li[data-version]")].map((li) => li.getAttribute("data-version"));
    expect(order).toEqual(["3", "2", "1"]);

    // v3: its own quote, from message 4c1f6a2e, said by its author.
    expect(link(3).getByText(V3_QUOTE).tagName).toBe("Q");
    const refs = link(3).getAllByText(/^Elena Rossi · message /).map((el) => [el.textContent, el.getAttribute("title")]);
    expect(refs).toEqual([
      ["Elena Rossi · message 4c1f6a2e", MSG_V3],
      ["Elena Rossi · message 9a3e2c55", MSG_OTHER],
    ]);
    // The version's own quote is not repeated from the evidence.
    expect(link(3).getAllByText(V3_QUOTE)).toHaveLength(1);
    // What each version changed from; seeded versions say they have no message.
    expect(link(3).getByText("Changed from v2: Public launch moved to February 10.")).toBeTruthy();
    expect(link(1).getByText("First recorded")).toBeTruthy();
    expect(link(2).getByText("Elena Rossi · seed record")).toBeTruthy();
    expect(screen.queryByTestId("reconciliation-flag")).toBeNull();
    expect(screen.queryByTestId("hindsight-history")).toBeNull();
  });

  it("a new version is gathering until evidence.ready for that version brings its quotes", async () => {
    renderDrawer();
    await waitFor(() => expect(link(3).getByText("Marketing can live with the 24th.")).toBeTruthy());
    reviseD004();
    expect(link(4).getByText("gathering evidence")).toBeTruthy();
    expect(link(4).getByText("Changed from v3: Public launch moved to February 24.")).toBeTruthy();

    // Late evidence for v3 stays on v3: v4 is still gathering.
    send("evidence.ready", { decision_id: "D-004", version: 3, quotes: [{ text: "Late v3 quote.", source_message_id: MSG_OTHER }], reconciled: true });
    expect(link(3).getByText("Late v3 quote.")).toBeTruthy();
    expect(link(4).getByText("gathering evidence")).toBeTruthy();
    expect(link(4).queryByText("Late v3 quote.")).toBeNull();

    send("evidence.ready", { decision_id: "D-004", version: 4, quotes: [{ text: "Push it a month.", source_message_id: MSG_V4 }], reconciled: true });
    expect(link(4).queryByText("gathering evidence")).toBeNull();
    expect(link(4).getByText("Push it a month.")).toBeTruthy();
    expect(link(4).getByText(/· message abcdef12$/)).toBeTruthy();
  });

  it("evidence.unavailable ends gathering live, in the chain and the evidence panel", async () => {
    renderDrawer();
    await waitFor(() => expect(link(3).getByText("Marketing can live with the 24th.")).toBeTruthy());
    reviseD004();
    expect(link(4).getByText("gathering evidence")).toBeTruthy();
    send("evidence.unavailable", { decision_id: "D-004", version: 4 });
    expect(link(4).getByText("evidence unavailable")).toBeTruthy();
    expect(link(4).queryByText("gathering evidence")).toBeNull();
    act(() => graphStore.getState().select("D-004", 4));
    expect(within(screen.getByTestId("evidence-panel")).getByText("Evidence unavailable.")).toBeTruthy();
  });

  it("reads gathering and unavailable from the Postgres evidence rows too", async () => {
    renderDrawer(
      detailWith((d) => {
        d.evidence = d.evidence?.map((e) => (e.version === 3 ? { version: 3, status: "gathering" } : e.version === 2 ? { version: 2, status: "unavailable" } : e));
      }),
    );
    await waitFor(() => expect(link(3).getByText("gathering evidence")).toBeTruthy());
    expect(link(2).getByText("evidence unavailable")).toBeTruthy();
    expect(link(1).queryByText(/gathering|unavailable/)).toBeNull();
  });

  it("flags the decision and the version when Postgres and Hindsight disagree", async () => {
    renderDrawer();
    await waitFor(() => expect(link(3).getByText("Marketing can live with the 24th.")).toBeTruthy());
    reviseD004();
    send("evidence.ready", { decision_id: "D-004", version: 4, quotes: [], reconciled: false });
    expect(screen.getByTestId("reconciliation-flag").textContent).toBe(
      "⚑ Reconciliation flag: memory and records disagree on v4",
    );
    expect(link(4).getByText(/Not reconciled/)).toBeTruthy();
    expect(link(3).queryByText(/Not reconciled/)).toBeNull();
  });

  it("shows the flag from a reconciled = false row of GET /decisions/{id}", async () => {
    renderDrawer(detailWith((d) => void (d.evidence![0].reconciled = false)));
    await waitFor(() => expect(screen.getByTestId("reconciliation-flag").textContent).toMatch(/on v3$/));
  });

  it("shows Hindsight's observation history, newest first, when the evidence has one", async () => {
    renderDrawer(
      detailWith((d) => {
        d.evidence![0].history = [
          { text: "[D-004 v1] Launch January 20.", changed_at: "2026-06-25T00:00:00Z" },
          { text: "[D-004 v2] Launch February 10.", changed_at: "2026-08-14T00:00:00Z" },
        ] as unknown as Record<string, never>[];
      }),
    );
    const history = await screen.findByTestId("hindsight-history");
    expect(history.textContent).toMatch(/Hindsight observation history · as of v3/);
    expect([...history.querySelectorAll("li")].map((li) => li.textContent)).toEqual([
      "[D-004 v2] Launch February 10. · Aug 14",
      "[D-004 v1] Launch January 20. · Jun 25",
    ]);
  });
});
