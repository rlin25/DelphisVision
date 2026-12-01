// Labels and number formats for the health panel (DV-075).
import type { Usage } from "../../lib/api/client";
import type { UsagePayload } from "../../lib/store";
import type { Level, LiveComponent } from "./healthStore";

export const COMPONENT_LABEL: Record<LiveComponent, string> = {
  memory_layer: "Memory layer",
  model_provider: "Model provider",
  queue: "Queue",
};

export const LEVEL_LABEL: Record<Level, string> = { ok: "ok", slow: "slow", down: "down" };

/** "820 ms", "1.5 s", "12 s". */
export function formatLatency(ms: number): string {
  if (ms < 1000) return `${Math.round(ms)} ms`;
  const s = ms / 1000;
  return `${s < 10 ? s.toFixed(1) : Math.round(s)} s`;
}

export function formatUsd(usd: number): string {
  return `$${usd.toFixed(usd < 1 ? 3 : 2)}`;
}

export const USAGE_LABEL: Record<Usage["state"], string> = {
  ok: "within budget",
  near_cap: "near the cap",
  at_capacity: "at capacity",
};

/** GET /usage's shape, or the usage.updated payload ({ used, limit, state }) turned into it. */
export function asUsage(usage: Usage | UsagePayload | null | undefined): Usage | null {
  if (!usage) return null;
  if ("used_usd" in usage) return usage;
  return { used_usd: usage.used, limit_usd: usage.limit, state: usage.state };
}

/** The meter's fill, 0 to 1. */
export function usageFraction(usage: Usage): number {
  const f = usage.fraction_used ?? (usage.limit_usd > 0 ? usage.used_usd / usage.limit_usd : 0);
  return Math.min(1, Math.max(0, f));
}

/** The badge's sentence for a degraded component, e.g. "Memory layer is slow". */
export function degradedSentence(component: LiveComponent, level: Exclude<Level, "ok">): string {
  return `${COMPONENT_LABEL[component]} is ${level}`;
}

/** "just now", "4 min ago", "2 h ago": how long before `now` (ms epoch) `iso` was. */
export function formatAgo(iso: string, now: number | null = null): string {
  const then = Date.parse(iso);
  if (Number.isNaN(then)) return "unknown";
  const minutes = Math.floor(Math.max(0, (now ?? Date.now()) - then) / 60_000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes} min ago`;
  return `${Math.floor(minutes / 60)} h ago`;
}
