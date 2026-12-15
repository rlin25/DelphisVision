"use client";

import { useEffect, useMemo, useState } from "react";
import type { GraphSnapshot } from "../../lib/api/client";
import {
  type ConnectOptions,
  graphStore,
  useGraphActions,
  useGraphConnection,
  useGraphError,
  useGraphFocus,
  useGraphSnapshot,
  useSelection,
} from "../../lib/store";
import { useRevisionSequence, useSequenceRun } from "../../lib/revision";
import { relevance, useFilter } from "../../lib/view";
import { FilterBar } from "../filter/FilterBar";
import "../revision/revision.css";
import { DecisionGraph, type GraphSequence } from "./DecisionGraph";
import "./graph.css";

/**
 * NEXT_PUBLIC_DV_FIXTURE=1 (at build time) renders a static snapshot without the API: the seed,
 * or with `?fixture=ghosts` the seed plus pending ghosts of every kind (tools/graph_fixture.py).
 */
export const USE_FIXTURE = process.env.NEXT_PUBLIC_DV_FIXTURE === "1";

/** The fixture snapshot in fixture mode (undefined while it loads), null in live mode. */
function useFixture(): GraphSnapshot | null | undefined {
  const [fixture, setFixture] = useState<GraphSnapshot | null | undefined>(USE_FIXTURE ? undefined : null);
  useEffect(() => {
    if (!USE_FIXTURE) return;
    // Fixture builds only: lets screenshot scripts replay events (e.g. a Slack approval).
    (window as unknown as { __dvGraphStore?: typeof graphStore }).__dvGraphStore = graphStore;
    let live = true;
    const wantsGhosts = new URLSearchParams(window.location.search).get("fixture") === "ghosts";
    const load = wantsGhosts ? import("../../fixtures/graph.ghosts.json") : import("../../fixtures/graph.seed.json");
    load.then((m) => live && setFixture(m.default as GraphSnapshot));
    return () => {
      live = false;
    };
  }, []);
  return fixture;
}

/**
 * Connects the graph store (GET /graph plus the event stream, or the dev fixture) and renders the
 * decision graph from it. `connection` overrides where it connects (the /live page). Clicking a version node selects it in the store, which every panel follows.
 */
export function GraphPanel({ connection }: { connection?: ConnectOptions } = {}) {
  const fixture = useFixture();
  return (
    <div className="flex h-full min-h-0 flex-col">
      <FilterBar />
      <div className="relative min-h-0 flex-1">
        {fixture === undefined ? (
          <div className="dv-graph dv-graph--loading">Loading the graph…</div>
        ) : (
          <ConnectedGraph fixture={fixture} connection={connection} />
        )}
      </div>
    </div>
  );
}

function ConnectedGraph({ fixture, connection }: { fixture: GraphSnapshot | null; connection?: ConnectOptions }) {
  useGraphConnection(fixture, connection);
  const snapshot = useGraphSnapshot();
  const error = useGraphError();
  const selection = useSelection();
  const focus = useGraphFocus();
  const { select } = useGraphActions();
  const filter = useFilter();
  const highlight = useMemo(
    () => (filter && snapshot ? { filter, matches: relevance(snapshot, filter) } : null),
    [filter, snapshot],
  );
  useRevisionSequence();
  const run = useSequenceRun();
  const sequence = useMemo<GraphSequence | null>(
    () => (run ? { ...run.target, phase: run.phase } : null),
    [run],
  );

  if (!snapshot && error) {
    return (
      <div className="dv-graph dv-graph--loading" role="alert">
        Could not load the graph ({error}).
      </div>
    );
  }
  if (!snapshot) return <div className="dv-graph dv-graph--loading">Loading the graph…</div>;
  return <DecisionGraph snapshot={snapshot} selection={selection} onSelectVersion={select} focus={focus} sequence={sequence} highlight={highlight} />;
}
