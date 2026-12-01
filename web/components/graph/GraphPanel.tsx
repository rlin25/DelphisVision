"use client";

import { useEffect, useState } from "react";
import { createApiClient, loadGraph, type GraphSnapshot } from "../../lib/api/client";
import { DecisionGraph } from "./DecisionGraph";
import "./graph.css";

/**
 * NEXT_PUBLIC_DV_FIXTURE=1 (at build time) renders a static snapshot without the API: the seed,
 * or with `?fixture=ghosts` the seed plus pending ghosts of every kind (tools/graph_fixture.py).
 */
export const USE_FIXTURE = process.env.NEXT_PUBLIC_DV_FIXTURE === "1";

async function fetchSnapshot(signal: AbortSignal): Promise<GraphSnapshot> {
  if (USE_FIXTURE) {
    const wantsGhosts = new URLSearchParams(window.location.search).get("fixture") === "ghosts";
    const fixture = wantsGhosts
      ? await import("../../fixtures/graph.ghosts.json")
      : await import("../../fixtures/graph.seed.json");
    return fixture.default as GraphSnapshot;
  }
  return loadGraph(createApiClient(), signal);
}

/** Loads GET /graph (or the dev fixture) and renders the decision graph. */
export function GraphPanel() {
  const [snapshot, setSnapshot] = useState<GraphSnapshot | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const ctrl = new AbortController();
    fetchSnapshot(ctrl.signal).then(setSnapshot, (err: unknown) => {
      if (!ctrl.signal.aborted) setError(err instanceof Error ? err.message : String(err));
    });
    return () => ctrl.abort();
  }, []);

  if (error) {
    return (
      <div className="dv-graph dv-graph--loading" role="alert">
        Could not load the graph ({error}).
      </div>
    );
  }
  if (!snapshot) return <div className="dv-graph dv-graph--loading">Loading the graph…</div>;
  return <DecisionGraph snapshot={snapshot} />;
}
