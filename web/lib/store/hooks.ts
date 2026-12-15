// React hooks over the app's graph store. Components read through these, never the raw store.
import { useEffect } from "react";
import { useStore } from "zustand";
import { useShallow } from "zustand/react/shallow";
import type { GraphSnapshot } from "../api/client";
import { connectEvents, loadStaticSnapshot, type ConnectOptions } from "./connector";
import {
  selectGhostsFor,
  selectHasNewVersion,
  selectIsSelected,
  selectPendingGhosts,
  selectSelectedDecision,
  selectSelectedVersion,
  selectSnapshot,
  selectVersionsOf,
} from "./selectors";
import type { EvidenceState } from "./reducer";
import { graphStore, type GraphActions, type GraphStoreState } from "./store";

/** Any slice of the store. Return primitives or stored references, or wrap with useShallow. */
export function useGraphStore<T>(selector: (s: GraphStoreState) => T): T {
  return useStore(graphStore, selector);
}

/**
 * Connects the store to the API for the lifetime of the calling component: snapshot, SSE stream,
 * reconnect and resync. With `fixture`, loads that snapshot instead and opens no stream.
 */
export function useGraphConnection(fixture?: GraphSnapshot | null, options?: ConnectOptions): void {
  useEffect(() => {
    if (fixture) {
      loadStaticSnapshot(fixture, options?.store);
      return;
    }
    return connectEvents(options);
    // Options are read once per mount; a new fixture object reloads.
  }, [fixture]);
}

export const useGraphSnapshot = () => useGraphStore(selectSnapshot);
export const useGraphStatus = () => useGraphStore((s) => s.status);
export const useGraphError = () => useGraphStore((s) => s.error);
export const useConnectionState = () => useGraphStore((s) => s.connection);

export const useSelection = () => useGraphStore((s) => s.selection);
export const useSelectedDecision = () => useGraphStore(selectSelectedDecision);
export const useSelectedVersion = () => useGraphStore(selectSelectedVersion);
export const useIsSelected = (decisionId: string, version?: number) =>
  useGraphStore((s) => selectIsSelected(s, decisionId, version));
export const useDecision = (decisionId: string | null | undefined) =>
  useGraphStore((s) => (decisionId ? (s.decisions[decisionId] ?? null) : null));
export const useDecisionVersions = (decisionId: string | null | undefined) =>
  useGraphStore((s) => selectVersionsOf(s, decisionId));

/** { decisionId, version } of the newer version the badge offers, or null (NewVersionBadge). */
export const useNewVersionAvailable = () => useGraphStore((s) => s.newVersionAvailable);
export const useHasNewVersion = () => useGraphStore(selectHasNewVersion);
/** Where the graph view should move next ({ decisionId, version, seq }), or null. */
export const useGraphFocus = () => useGraphStore((s) => s.focus);

export const usePendingGhosts = () => useGraphStore(selectPendingGhosts);
export const useGhostsFor = (decisionId: string) =>
  useGraphStore(useShallow((s) => selectGhostsFor(s, decisionId)));
export const useGhostResolution = (ghostId: string) => useGraphStore((s) => s.resolvedGhosts[ghostId] ?? null);
/** Live evidence of a decision by version (empty until an evidence event arrives). */
export const useEvidence = (decisionId: string | null | undefined) =>
  useGraphStore((s) => (decisionId ? (s.evidence[decisionId] ?? NO_EVIDENCE) : NO_EVIDENCE));
const NO_EVIDENCE: Readonly<Record<number, EvidenceState>> = Object.freeze({});
export const useFailedMessage = (messageId: string) => useGraphStore((s) => s.failedMessages[messageId] ?? null);
export const useUsage = () => useGraphStore((s) => s.usage);
export const useHealth = () => useGraphStore((s) => s.health);
export const useRecentEvents = () => useGraphStore((s) => s.recentEvents);

/** The store's actions (stable references). */
export function useGraphActions(): Pick<GraphActions, "select" | "navigate" | "showNewVersion" | "dismissNewVersion"> {
  return useGraphStore(
    useShallow((s) => ({
      select: s.select,
      navigate: s.navigate,
      showNewVersion: s.showNewVersion,
      dismissNewVersion: s.dismissNewVersion,
    })),
  );
}
