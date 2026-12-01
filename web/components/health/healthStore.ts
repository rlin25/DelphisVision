// Health panel data (DV-075): GET /health polled while any health component is mounted, merged
// with the live `system.degraded` states the graph store keeps (useHealth). One poll is shared by
// every mounted HealthPanel and DegradedBadge.
import { useEffect } from "react";
import { useStore } from "zustand";
import { createStore, type StoreApi } from "zustand/vanilla";
import { ApiError, createApiClient, type Health, type Usage } from "../../lib/api/client";
import { graphStore, type GraphStoreState } from "../../lib/store";

export const HEALTH_POLL_MS = 15_000;

export type Level = "ok" | "slow" | "down";
/** Components the event stream can report on (DegradedPayload.component). */
export type LiveComponent = "memory_layer" | "model_provider" | "queue";

export interface HealthSource {
  getHealth: (signal?: AbortSignal) => Promise<Health>;
  getUsage: (signal?: AbortSignal) => Promise<Usage>;
}

export interface HealthState {
  report: Health | null;
  /** When `report` arrived (ms epoch), or null before the first answer. */
  polledAt: number | null;
  /** The last poll failed: the API itself did not answer. */
  unreachable: boolean;
  /** GET /usage, used until the event stream sends usage.updated. */
  usage: Usage | null;
  /** When each live component last changed in the graph store (ms epoch). */
  liveChangedAt: Partial<Record<LiveComponent, number>>;
}

const initial: HealthState = { report: null, polledAt: null, unreachable: false, usage: null, liveChangedAt: {} };

export const healthStore: StoreApi<HealthState> = createStore<HealthState>(() => ({ ...initial }));

let source: HealthSource | null = null;
let subscribers = 0;
let timer: ReturnType<typeof setInterval> | null = null;
let abort: AbortController | null = null;
let unwatchStore: (() => void) | null = null;
let intervalMs = HEALTH_POLL_MS;

/** Replaces the API (tests) and the poll interval. Call before the first component mounts. */
export function configureHealth(options: { source?: HealthSource | null; intervalMs?: number } = {}): void {
  source = options.source ?? null;
  intervalMs = options.intervalMs ?? HEALTH_POLL_MS;
}

/** Back to the initial state (tests). */
export function resetHealth(): void {
  stop();
  subscribers = 0;
  healthStore.setState({ ...initial, liveChangedAt: {} }, true);
}

function api(): HealthSource {
  source ??= createApiClient();
  return source;
}

export async function pollHealth(): Promise<void> {
  abort?.abort();
  const controller = new AbortController();
  abort = controller;
  try {
    const report = await api().getHealth(controller.signal);
    if (controller.signal.aborted) return;
    healthStore.setState({ report, polledAt: Date.now(), unreachable: false });
  } catch {
    if (controller.signal.aborted) return;
    healthStore.setState({ unreachable: true });
  }
}

async function loadUsage(): Promise<void> {
  if (graphStore.getState().usage) return;
  try {
    healthStore.setState({ usage: await api().getUsage() });
  } catch (err) {
    // 404: no session yet; the meter appears with the first usage.updated.
    if (!(err instanceof ApiError)) return;
  }
}

function start(): void {
  void pollHealth();
  void loadUsage();
  timer = setInterval(() => void pollHealth(), intervalMs);
  let previous = graphStore.getState().health;
  unwatchStore = graphStore.subscribe((s: GraphStoreState) => {
    if (s.health === previous) return;
    const changed: Partial<Record<LiveComponent, number>> = {};
    for (const key of Object.keys(s.health) as LiveComponent[]) {
      if (s.health[key] !== previous[key]) changed[key] = Date.now();
    }
    previous = s.health;
    healthStore.setState((h) => ({ liveChangedAt: { ...h.liveChangedAt, ...changed } }));
  });
}

function stop(): void {
  if (timer !== null) clearInterval(timer);
  timer = null;
  abort?.abort();
  abort = null;
  unwatchStore?.();
  unwatchStore = null;
}

/** Keeps the shared poll running while the calling component is mounted. */
export function useHealthPolling(): void {
  useEffect(() => {
    subscribers += 1;
    if (subscribers === 1) start();
    return () => {
      subscribers -= 1;
      if (subscribers === 0) stop();
    };
  }, []);
}

/**
 * A component's state: the poll's, unless the event stream told this sandbox something newer.
 * `queue` has no poll field and comes only from the stream.
 */
export function mergedLevel(
  component: LiveComponent,
  health: HealthState,
  live: Partial<Record<LiveComponent, Level>>,
): Level | null {
  const polled = component === "queue" ? undefined : health.report?.[component];
  const streamed = live[component];
  if (streamed === undefined) return polled ?? null;
  if (polled === undefined) return streamed;
  const changedAt = health.liveChangedAt[component] ?? 0;
  return changedAt > (health.polledAt ?? 0) ? streamed : polled;
}

export function useHealthState<T>(selector: (s: HealthState) => T): T {
  return useStore(healthStore, selector);
}
