// Hindsight in words (DESIGN-BRIEF "Hindsight stays visible"): the ghost's "why this one" line, one
// wording for the graph node and the chat card, and the drawer's belief text.
import type { Ghost } from "../../lib/api/client";

/**
 * "Hindsight matched D-004 · 3 versions" when recall found the target; "Matched from all active
 * decisions" when recall failed or timed out and the classifier saw every active decision; for a
 * new decision proposed after a recall, how many related decisions Hindsight offered. Null when the
 * ghost does not say how it was found.
 */
export function matchLine(ghost: Ghost, versionsOfTarget: number): string | null {
  if (ghost.candidate_source === "all_active") return "Matched from all active decisions";
  if (ghost.candidate_source !== "recall") return null;
  if (ghost.target_decision_id) {
    const versions = versionsOfTarget ? ` · ${versionsOfTarget} version${versionsOfTarget === 1 ? "" : "s"}` : "";
    return `Hindsight matched ${ghost.target_decision_id}${versions}`;
  }
  const n = ghost.candidate_matches?.length ?? 0;
  return n
    ? `Hindsight recalled ${n} related decision${n === 1 ? "" : "s"}, none revised`
    : "Hindsight recalled no related decision";
}

/** Observation text without the `[D-004 v3]` retain markers Hindsight carries over from sources. */
export function beliefText(observation: string): string {
  return observation
    .replace(/\[D-\d{3,} v\d+\]\s*/g, "")
    .replace(/\s+/g, " ")
    .trim();
}
