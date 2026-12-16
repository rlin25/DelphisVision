// Small display helpers shared by the drawer and the timeline.
import type { Decision, DecisionVersion } from "../../lib/api/client";

export const TEAM_LABEL: Record<Decision["team"], string> = {
  engineering: "Engineering",
  product: "Product",
  marketing: "Marketing",
  finance: "Finance",
};

export const shortDate = (iso: string) =>
  new Date(iso).toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" });

const DAY_MS = 86_400_000;

/** "today", "1 day ago", "45 days ago" (dates in the future read as "today"). */
export function daysAgo(iso: string, now: number): string {
  const days = Math.max(0, Math.floor((now - Date.parse(iso)) / DAY_MS));
  if (days === 0) return "today";
  return days === 1 ? "1 day ago" : `${days} days ago`;
}

export type VersionState = "active" | "superseded" | "withdrawn";

/**
 * How one version reads in the drawer and timeline: only the current one can be active, and a
 * decision another one replaced reads superseded, as its node does in the graph.
 */
export function versionState(decision: Decision, v: DecisionVersion): VersionState {
  if (v.kind === "withdrawn") return "withdrawn";
  if (v.version !== decision.current_version || decision.status === "superseded") return "superseded";
  return decision.status === "withdrawn" ? "withdrawn" : "active";
}

export const STATE_LABEL: Record<VersionState, string> = {
  active: "Active",
  superseded: "Superseded",
  withdrawn: "Withdrawn",
};
