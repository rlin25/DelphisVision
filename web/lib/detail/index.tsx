"use client";
// GET /decisions/{id} for the drawer (evidence and people). The graph store stays the one source
// of what is selected and of the versions; this only fills in what the snapshot does not carry.
import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { createApiClient, type DecisionDetail } from "../api/client";

export type DetailSource = (decisionId: string, signal: AbortSignal) => Promise<DecisionDetail>;

/** The API, through the typed client (same-origin, dv_session cookie). */
export function apiDetailSource(client = createApiClient()): DetailSource {
  return (decisionId, signal) => client.getDecision(decisionId, signal);
}

/** NEXT_PUBLIC_DV_FIXTURE=1: replies built from the seed by tools/detail_fixture.py. */
export const fixtureDetailSource: DetailSource = async (decisionId) => {
  const fixture = (await import("../../fixtures/decisions.seed.json")).default as unknown as Record<
    string,
    DecisionDetail
  >;
  const detail = fixture[decisionId];
  if (!detail) throw new Error(`no fixture for ${decisionId}`);
  return detail;
};

const DetailSourceContext = createContext<DetailSource | null>(null);

export function DetailSourceProvider({ source, children }: { source: DetailSource; children: ReactNode }) {
  return <DetailSourceContext.Provider value={source}>{children}</DetailSourceContext.Provider>;
}

let defaultSource: DetailSource | null = null;
function useDetailSource(): DetailSource {
  const source = useContext(DetailSourceContext);
  if (source) return source;
  defaultSource ??= process.env.NEXT_PUBLIC_DV_FIXTURE === "1" ? fixtureDetailSource : apiDetailSource();
  return defaultSource;
}

export type DetailState =
  | { status: "idle"; detail: null }
  | { status: "loading"; detail: DecisionDetail | null }
  | { status: "ready"; detail: DecisionDetail }
  | { status: "error"; detail: DecisionDetail | null; error: string };

/**
 * The detail of `decisionId`, refetched whenever `revision` changes (pass the decision's
 * current_version, so a new version or new evidence brings fresh people and evidence). While a
 * refetch runs, the previous detail of the same decision stays visible.
 */
export function useDecisionDetail(decisionId: string | null | undefined, revision: number | string = 0): DetailState {
  const source = useDetailSource();
  const [state, setState] = useState<{ key: string | null; value: DetailState }>({
    key: null,
    value: { status: "idle", detail: null },
  });
  const key = decisionId ? `${decisionId}#${revision}` : null;

  useEffect(() => {
    if (!decisionId) return;
    const ctrl = new AbortController();
    setState((prev) => {
      const keep = prev.value.detail?.decision.decision_id === decisionId ? prev.value.detail : null;
      return { key, value: { status: "loading", detail: keep } };
    });
    source(decisionId, ctrl.signal).then(
      (detail) => !ctrl.signal.aborted && setState({ key, value: { status: "ready", detail } }),
      (err: unknown) => {
        if (ctrl.signal.aborted) return;
        const error = err instanceof Error ? err.message : String(err);
        setState((prev) => ({ key, value: { status: "error", detail: prev.value.detail, error } }));
      },
    );
    return () => ctrl.abort();
  }, [source, decisionId, key]);

  if (!decisionId) return { status: "idle", detail: null };
  // Never hand back another decision's detail, even for the render before the effect runs.
  const v = state.value;
  if (v.detail && v.detail.decision.decision_id !== decisionId) return { status: "loading", detail: null };
  if (state.key !== key && v.status === "ready") return { status: "loading", detail: v.detail };
  return v;
}
