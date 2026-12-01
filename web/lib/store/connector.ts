// Keeps the store in step with the server: GET /graph for the snapshot, GET /events (SSE) for
// changes. Protocol (contracts/openapi.yaml /events, api/dv_api/events.py):
// * Subscribe first, then fetch the snapshot. Events that arrive meanwhile are buffered and
//   replayed through the guards, so the ones the snapshot already covers drop as stale.
// * While the EventSource is CONNECTING after an error the browser reconnects by itself and sends
//   Last-Event-ID, so the stream resumes where it stopped.
// * `system.resync` (or a guard that finds a gap) means local state is behind: refetch GET /graph.
// * The browser gives up (CLOSED) when the server answers with an error status, e.g. the
//   no-session 404 after the sandbox expired. Then POST /session (idempotent: start or resume),
//   and open a fresh stream and snapshot after a backoff.
import { API_BASE, createApiClient, loadGraph, type ApiClient, type GraphSnapshot } from "../api/client";
import { parseEvent } from "./events";
import type { ApplyOutcome } from "./reducer";
import { graphStore, type GraphStore } from "./store";

/** The subset of EventSource the connector uses (lets tests pass a fake). */
export interface EventSourceLike {
  readonly readyState: number;
  onopen: ((this: EventSourceLike, ev: Event) => unknown) | null;
  onmessage: ((this: EventSourceLike, ev: MessageEvent) => unknown) | null;
  onerror: ((this: EventSourceLike, ev: Event) => unknown) | null;
  close(): void;
}

export type EventSourceFactory = (url: string) => EventSourceLike;

export interface ConnectOptions {
  store?: GraphStore;
  client?: ApiClient;
  /** Defaults to `${API_BASE}/events`. */
  eventsUrl?: string;
  /** Defaults to the browser's EventSource with credentials. */
  eventSource?: EventSourceFactory;
  /** Defaults to loadGraph(client), which starts a session on 404. */
  fetchSnapshot?: (signal: AbortSignal) => Promise<GraphSnapshot>;
  /** Delays before restarting a closed stream, by attempt; the last one repeats. */
  backoffMs?: number[];
  /**
   * Runs before a closed stream is reopened. Defaults to POST /session (start or resume the
   * visitor's sandbox); the /live page passes a no-op, since it never starts a session.
   */
  beforeRestart?: () => Promise<unknown>;
}

/** EventSource.CLOSED; spelled out so this module loads where EventSource does not exist. */
const CLOSED = 2;
const DEFAULT_BACKOFF_MS = [500, 1000, 2000, 5000, 10000];

/** Opens the stream and loads the graph into the store. Returns a function that stops both. */
export function connectEvents(opts: ConnectOptions = {}): () => void {
  const store = opts.store ?? graphStore;
  const client = opts.client ?? createApiClient();
  const url = opts.eventsUrl ?? `${API_BASE}/events`;
  const open: EventSourceFactory =
    opts.eventSource ?? ((u) => new EventSource(u, { withCredentials: true }) as EventSourceLike);
  const fetchSnapshot = opts.fetchSnapshot ?? ((signal) => loadGraph(client, signal));
  const backoff = opts.backoffMs ?? DEFAULT_BACKOFF_MS;
  const beforeRestart = opts.beforeRestart ?? (() => client.startSession());

  let stopped = false;
  let es: EventSourceLike | null = null;
  let attempt = 0;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let snapshotCtrl: AbortController | null = null;
  let reloadAgain = false;

  const act = () => store.getState();

  function onOutcomes(outcomes: ApplyOutcome[]) {
    if (outcomes.includes("resync")) void reload();
  }

  /** Fetches GET /graph into the store; a second request while one runs queues one more fetch. */
  async function reload(): Promise<void> {
    if (stopped) return;
    if (snapshotCtrl) {
      reloadAgain = true;
      return;
    }
    act().beginLoading();
    const ctrl = new AbortController();
    snapshotCtrl = ctrl;
    try {
      do {
        reloadAgain = false;
        const snapshot = await fetchSnapshot(ctrl.signal);
        if (stopped || ctrl.signal.aborted) return;
        onOutcomes(act().loadSnapshot(snapshot));
      } while (reloadAgain && !stopped);
    } catch (err) {
      if (!stopped && !ctrl.signal.aborted) {
        act().setError(err instanceof Error ? err.message : String(err));
        scheduleRestart();
      }
    } finally {
      if (snapshotCtrl === ctrl) snapshotCtrl = null;
    }
  }

  function start() {
    if (stopped) return;
    act().setConnection("connecting");
    const source = open(url);
    es = source;
    source.onopen = () => {
      if (es !== source) return;
      attempt = 0;
      act().setConnection("open");
    };
    source.onmessage = (ev) => {
      if (es !== source) return;
      const event = parseEvent(String(ev.data));
      if (event) onOutcomes([act().receive(event)]);
    };
    source.onerror = () => {
      if (es !== source) return;
      if (source.readyState === CLOSED) {
        act().setConnection("closed");
        scheduleRestart();
      } else {
        act().setConnection("reconnecting");
      }
    };
    void reload();
  }

  function scheduleRestart() {
    if (stopped || timer) return;
    es?.close();
    es = null;
    snapshotCtrl?.abort();
    snapshotCtrl = null;
    const delay = backoff[Math.min(attempt, backoff.length - 1)] ?? 1000;
    attempt += 1;
    timer = setTimeout(async () => {
      timer = null;
      try {
        // A closed stream is most often the no-session 404: start or resume the sandbox first.
        await beforeRestart();
      } catch {
        // The snapshot fetch below reports the error and schedules the next attempt.
      }
      // A fresh EventSource sends no Last-Event-ID, so the snapshot is reloaded too.
      start();
    }, delay);
  }

  start();
  return () => {
    stopped = true;
    if (timer) clearTimeout(timer);
    es?.close();
    es = null;
    snapshotCtrl?.abort();
    act().setConnection("idle");
  };
}

/** Loads a fixed snapshot (the dev fixture) with no stream. */
export function loadStaticSnapshot(snapshot: GraphSnapshot, store: GraphStore = graphStore): void {
  store.getState().beginLoading();
  store.getState().loadSnapshot(snapshot);
}
