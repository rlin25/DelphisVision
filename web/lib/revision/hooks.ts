// React hooks over the revision sequence. Components read through these, never the raw store.
import { useEffect } from "react";
import { useStore } from "zustand";
import { useGraphStore } from "../store";
import { findLastRevision, revisionSequence, type SequenceRun } from "./controller";
import type { SequencePhase } from "./sequence";

/** True when stored data holds a revision Replay can re-run. */
export const useCanReplay = (): boolean => useGraphStore((s) => findLastRevision(s) !== null);

/** The run in progress, or null when the graph shows its plain final state. */
export const useSequenceRun = (): SequenceRun | null => useStore(revisionSequence.store, (s) => s.run);

/** The phase in progress, or null. */
export const useSequencePhase = (): SequencePhase | null =>
  useStore(revisionSequence.store, (s) => s.run?.phase ?? null);

/** True during step 4: drawer, timeline and chat flash a gold inset. */
export const useRevisionFlash = (): boolean => useSequencePhase() === "flash";

/** Lets live approvals in the graph store run the sequence, for the caller's lifetime. */
export function useRevisionSequence(): void {
  useEffect(() => revisionSequence.attach(), []);
}
