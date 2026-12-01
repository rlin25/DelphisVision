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
  /** The last 429 `at_capacity` refusal (DV-077), until the meter says otherwise. */
  capacity: CapacityRefusal | null;
}

/**
 * A 429 `at_capacity` from POST /messages (DV-071): `global` when the server sent a wait (the daily
 * cap reopens at the next UTC day), `session` when it did not (a session budget never refills).
 */
export interface CapacityRefusal {
  scope: "session" | "global";
  /** When new messages open again (ms epoch), for the global cap. */
  reopensAt: number | null;
}

const initial: HealthState = {
  report: null,
  polledAt: null,
  unreachable: false,
  usage: null,
  liveChangedAt: {},
  capacity: null,
};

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
  usageLoad = null;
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

let usageLoad: Promise<void> | null = null;
let usageToken = 0;

/**
 * GET /usage into the store, once at a time. Skipped when the stream already sent usage.updated,
 * unless `force` (after a capacity refusal, to learn global_state and the remaining estimate).
 */
export function loadUsage(force = false): Promise<void> {
  if (!force && graphStore.getState().usage) return Promise.resolve();
  // A forced read never reuses one already in flight: that one may predate the change.
  if (usageLoad && !force) return usageLoad;
  const token = ++usageToken;
  const load = (async () => {
    try {
      const usage = await api().getUsage();
      // An older answer that lands after a newer request is dropped.
      if (token === usageToken) setUsage(usage);
    } catch (err) {
      // 404: no session yet; the meter appears with the first usage.updated.
      if (!(err instanceof ApiError)) return;
    } finally {
      if (token === usageToken) usageLoad = null;
    }
  })();
  usageLoad = load;
  return load;
}

/** The meter from POST /session (SessionInfo.usage), when the chat starts the session. */
export function setUsage(usage: Usage): void {
  // The server's word is newer than a remembered refusal: a fresh sandbox, or the cap reopened.
  const capped = usage.state === "at_capacity" || usage.global_state === "at_capacity";
  healthStore.setState((h) => ({ usage, capacity: capped ? h.capacity : null }));
}

/**
 * Records a POST /messages refusal when it is the 429 `at_capacity` (anything else is ignored), so
 * the meter and the chat switch to the capacity state at once, then re-reads GET /usage.
 * Returns whether it was a capacity refusal.
 */
export function noteCapacityRefusal(err: unknown, now = Date.now()): boolean {
  if (!(err instanceof ApiError) || err.status !== 429 || err.body?.code !== "at_capacity") return false;
  const wait = err.body.retry_after_seconds ?? err.retryAfter ?? null;
  healthStore.setState({
    capacity: wait !== null ? { scope: "global", reopensAt: now + wait * 1000 } : { scope: "session", reopensAt: null },
  });
  void loadUsage(true);
  return true;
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
