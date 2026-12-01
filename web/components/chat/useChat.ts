"use client";
// The chat panel's behavior (DV-065): send messages, learn how each one ended, review ghosts, and
// turn store events into short system replies. Rendering lives in ChatPanel.tsx.
//
// How a sent message ends (openapi.yaml /messages, events.schema.json):
// * a ghost whose message_id matches arrives on the stream: a proposal reply, the card appears;
// * `message.failed` for it arrives: "couldn't process, try again" with a Retry button;
// * neither within a few seconds: the chat asks again with the same transaction_id. POST /messages
//   is idempotent on it and returns the original message's current status, so `dropped` turns
//   into "that didn't look like a decision" without a new model call or meter charge.
import { useCallback, useEffect, useRef, useState } from "react";
import { useStore } from "zustand";
import {
  ApiError,
  newTransactionId,
  type Ghost,
  type MessageAccepted,
  type ReviewAction,
  type ReviewResult,
  type SessionInfo,
} from "../../lib/api/client";
import { noteCapacityRefusal, setUsage } from "../health";
import { graphStore, selectPendingGhosts, type FailedPayload, type GraphStore, type GraphStoreState } from "../../lib/store";
import {
  COULD_NOT_PROCESS,
  MAX_MESSAGE_CHARS,
  MAX_PENDING_GHOSTS,
  NOT_A_DECISION,
  PENDING_CAP,
  RETRYING,
  STILL_WAITING,
  proposalReply,
  refusalReply,
  resolutionReply,
  reviewFailureReply,
  reviewReply,
  type Reply,
} from "./replies";

/** The API calls the chat makes (lib/api/client.ts createApiClient provides them all). */
export interface ChatApi {
  startSession(signal?: AbortSignal): Promise<SessionInfo>;
  postMessage(text: string, transactionId: string, signal?: AbortSignal): Promise<MessageAccepted | null>;
  retryMessage(messageId: string, signal?: AbortSignal): Promise<void>;
  postReview(ghostId: string, action: ReviewAction, transactionId: string, signal?: AbortSignal): Promise<ReviewResult>;
}

export type RetryState = "idle" | "busy" | "done";

export type ChatEntry =
  | { kind: "user"; id: string; text: string; state: "sending" | "sent" | "refused" }
  | { kind: "system"; id: string; reply: Reply; retry?: { messageId: string; state: RetryState } };

/** An entry before it has an id. */
type NewEntry = ChatEntry extends infer E ? (E extends ChatEntry ? Omit<E, "id"> : never) : never;

export interface ChatOptions {
  api: ChatApi;
  /** Defaults to the app's graph store. */
  store?: GraphStore;
  /** Skip GET of the prompts from POST /session and show these instead. */
  suggestedPrompts?: string[];
  /** Waits before each "how did it end?" check, in order; after the last, the chat stops asking. */
  checkDelaysMs?: number[];
  /** Ask for the session after the graph is ready, or after this long at the latest. */
  sessionGraceMs?: number;
}

/** Ghost p95 is 7 s (ACCEPTANCE.md); the classifier may take up to 8 s plus one retry. */
export const DEFAULT_CHECK_DELAYS_MS = [8_000, 5_000, 5_000, 10_000, 15_000];
const JUMP_WINDOW_MS = 15_000;

interface Track {
  messageId: string;
  transactionId: string;
  text: string;
  settled: boolean;
  checks: number;
  timer: ReturnType<typeof setTimeout> | null;
  /** A failure from before the latest retry; ignored. */
  ignoredFailure: FailedPayload | null;
}

export interface ChatModel {
  entries: ChatEntry[];
  prompts: string[];
  /** Pending ghosts to show as cards (reviewed ones leave at once). */
  pending: Ghost[];
  /** Ghosts with a review request in flight. */
  reviewing: ReadonlySet<string>;
  sending: boolean;
  send: (text: string) => Promise<boolean>;
  review: (ghostId: string, action: ReviewAction) => Promise<void>;
  retry: (messageId: string) => Promise<void>;
}

export function useChat({
  api,
  store = graphStore,
  suggestedPrompts,
  checkDelaysMs = DEFAULT_CHECK_DELAYS_MS,
  sessionGraceMs = 2_500,
}: ChatOptions): ChatModel {
  const [entries, setEntries] = useState<ChatEntry[]>([]);
  const [prompts, setPrompts] = useState<string[]>(suggestedPrompts ?? []);
  const [sending, setSending] = useState(false);
  const [hidden, setHidden] = useState<ReadonlySet<string>>(new Set());
  const [reviewing, setReviewing] = useState<ReadonlySet<string>>(new Set());
  const storeGhosts = useStore(store, selectPendingGhosts);
  const pending = hidden.size ? storeGhosts.filter((g) => !hidden.has(g.ghost_id)) : storeGhosts;

  const nextId = useRef(0);
  const tracks = useRef(new Map<string, Track>());
  /** Pending ghosts seen so far, latest copy, to word a reply once they leave. */
  const seen = useRef(new Map<string, Ghost>());
  const reviewingRef = useRef(new Set<string>());
  const jump = useRef<{ decisionId: string; version: number; until: number } | null>(null);
  const sendingRef = useRef(false);
  const alive = useRef(true);

  const append = useCallback((entry: NewEntry) => {
    const id = `c${++nextId.current}`;
    setEntries((list) => [...list, { ...entry, id } as ChatEntry]);
    return id;
  }, []);
  const say = useCallback((reply: Reply, retryMessageId?: string) => {
    append({ kind: "system", reply, ...(retryMessageId ? { retry: { messageId: retryMessageId, state: "idle" } } : {}) });
  }, [append]);
  const patch = useCallback((id: string, fn: (e: ChatEntry) => ChatEntry) => {
    setEntries((list) => list.map((e) => (e.id === id ? fn(e) : e)));
  }, []);

  const settle = (t: Track) => {
    t.settled = true;
    if (t.timer) clearTimeout(t.timer);
    t.timer = null;
  };

  const failed = useCallback((t: Track, failure: FailedPayload | null) => {
    settle(t);
    say(COULD_NOT_PROCESS, failure?.retryable === false ? undefined : t.messageId);
  }, [say]);

  /** Reconciles the chat with the store: proposals, failures, resolutions and the approve jump. */
  const sync = useCallback((s: GraphStoreState) => {
    const pendingNow = selectPendingGhosts(s);
    for (const t of tracks.current.values()) {
      if (t.settled) continue;
      const ghost = pendingNow.find((g) => g.message_id === t.messageId);
      if (ghost) {
        settle(t);
        say(proposalReply(ghost, ghost.target_decision_id ? (s.decisions[ghost.target_decision_id] ?? null) : null));
        continue;
      }
      const failure = s.failedMessages[t.messageId];
      if (failure && failure !== t.ignoredFailure) failed(t, failure);
    }
    const ids = new Set(pendingNow.map((g) => g.ghost_id));
    for (const [id, ghost] of seen.current) {
      if (ids.has(id)) continue;
      seen.current.delete(id);
      const why = s.resolvedGhosts[id];
      // A review this chat sent answers for itself; a snapshot reload is not a resolution.
      if (!why || reviewingRef.current.has(id)) continue;
      const target = ghost.target_decision_id ? (s.decisions[ghost.target_decision_id] ?? null) : null;
      say(resolutionReply(why, ghost, target));
    }
    for (const g of pendingNow) seen.current.set(g.ghost_id, g);
    const j = jump.current;
    if (j) {
      if (Date.now() > j.until) jump.current = null;
      else if ((s.versions[j.decisionId] ?? []).some((v) => v.version === j.version)) {
        jump.current = null;
        const sel = s.selection;
        if (sel?.decisionId !== j.decisionId || sel.version !== j.version) s.select(j.decisionId, j.version);
      }
    }
  }, [say, failed]);

  useEffect(() => {
    alive.current = true;
    sync(store.getState());
    const unsub = store.subscribe((s) => sync(s));
    const all = tracks.current;
    return () => {
      alive.current = false;
      unsub();
      for (const t of all.values()) if (t.timer) clearTimeout(t.timer);
    };
  }, [store, sync]);

  // Suggested prompts come from POST /session (idempotent). Ask once the graph connection has
  // established the session, so a first visit never creates two sessions at once.
  useEffect(() => {
    if (suggestedPrompts) return;
    const ctrl = new AbortController();
    let started = false;
    const start = () => {
      if (started) return;
      started = true;
      api.startSession(ctrl.signal).then(
        (info) => {
          if (ctrl.signal.aborted) return;
          setPrompts(info.suggested_prompts);
          setUsage(info.usage);
          if (info.demo_state === "resting") say(refusalReply(new ApiError(503, null)));
        },
        () => undefined,
      );
    };
    const ready = (status: string) => status !== "idle" && status !== "loading";
    if (ready(store.getState().status)) start();
    const unsub = store.subscribe((s) => ready(s.status) && start());
    const timer = setTimeout(start, sessionGraceMs);
    return () => {
      ctrl.abort();
      unsub();
      clearTimeout(timer);
    };
    // The session is fetched once per mount.
  }, []);

  const onStatus = useCallback((t: Track, status: MessageAccepted["status"]) => {
    if (t.settled) return;
    if (status === "dropped") {
      settle(t);
      say(selectPendingGhosts(store.getState()).length >= MAX_PENDING_GHOSTS ? PENDING_CAP : NOT_A_DECISION);
    } else if (status === "failed") {
      const failure = store.getState().failedMessages[t.messageId] ?? null;
      failed(t, failure !== t.ignoredFailure ? failure : null);
    }
  }, [failed, say, store]);

  const schedule = useCallback((t: Track) => {
    if (t.settled || !alive.current) return;
    const delay = checkDelaysMs[t.checks];
    if (delay === undefined) {
      settle(t);
      say(STILL_WAITING);
      return;
    }
    t.timer = setTimeout(async () => {
      t.timer = null;
      if (t.settled) return;
      t.checks += 1;
      try {
        const res = await api.postMessage(t.text, t.transactionId);
        if (res) onStatus(t, res.status);
      } catch {
        // Rate limited or offline: ask again later.
      }
      schedule(t);
    }, delay);
  }, [api, checkDelaysMs, onStatus, say]);

  const track = useCallback((accepted: MessageAccepted, text: string, transactionId: string) => {
    const t: Track = {
      messageId: accepted.message_id,
      transactionId,
      text,
      settled: false,
      checks: 0,
      timer: null,
      ignoredFailure: null,
    };
    tracks.current.set(t.messageId, t);
    sync(store.getState());
    onStatus(t, accepted.status);
    schedule(t);
  }, [onStatus, schedule, store, sync]);

  const send = useCallback(async (raw: string) => {
    const text = raw.trim();
    if (!text || sendingRef.current) return false;
    if (text.length > MAX_MESSAGE_CHARS) {
      say(refusalReply(new ApiError(413, null)));
      return false;
    }
    sendingRef.current = true;
    setSending(true);
    const entryId = append({ kind: "user", text, state: "sending" });
    const transactionId = newTransactionId();
    try {
      let accepted: MessageAccepted | null;
      try {
        accepted = await api.postMessage(text, transactionId);
      } catch (err) {
        // The sandbox expired: start or resume one, then send again with the same transaction.
        if (!(err instanceof ApiError) || err.status !== 404) throw err;
        await api.startSession();
        accepted = await api.postMessage(text, transactionId);
      }
      patch(entryId, (e) => ({ ...e, state: "sent" }) as ChatEntry);
      if (accepted) track(accepted, text, transactionId);
      return true;
    } catch (err) {
      patch(entryId, (e) => ({ ...e, state: "refused" }) as ChatEntry);
      // A 429 at_capacity also switches the meter and the message box to the capacity state.
      noteCapacityRefusal(err);
      say(refusalReply(err));
      return false;
    } finally {
      sendingRef.current = false;
      if (alive.current) setSending(false);
    }
  }, [api, append, patch, say, track]);

  const retry = useCallback(async (messageId: string) => {
    const t = tracks.current.get(messageId);
    const setRetry = (state: RetryState) =>
      setEntries((list) =>
        list.map((e) =>
          e.kind === "system" && e.retry?.messageId === messageId && e.retry.state !== "done"
            ? { ...e, retry: { messageId, state } }
            : e,
        ),
      );
    setRetry("busy");
    try {
      await api.retryMessage(messageId);
      setRetry("done");
      say(RETRYING);
      if (t) {
        t.ignoredFailure = store.getState().failedMessages[messageId] ?? null;
        t.settled = false;
        t.checks = 0;
        schedule(t);
      }
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setRetry("done");
        return;
      }
      setRetry("idle");
      noteCapacityRefusal(err);
      say(refusalReply(err));
    }
  }, [api, say, schedule, store]);

  const review = useCallback(async (ghostId: string, action: ReviewAction) => {
    // One request per card: a second click while the first is in flight does nothing.
    if (reviewingRef.current.has(ghostId)) return;
    const s = store.getState();
    const ghost = s.ghosts[ghostId] ?? seen.current.get(ghostId);
    if (!ghost) return;
    const target = ghost.target_decision_id ? (s.decisions[ghost.target_decision_id] ?? null) : null;
    reviewingRef.current.add(ghostId);
    setReviewing(new Set(reviewingRef.current));
    let keep = true;
    try {
      const result = await api.postReview(ghostId, action, newTransactionId());
      keep = false;
      say(reviewReply(result, { ghost, target }));
      if (result.result === "applied" && result.decision_id && result.version) {
        // The view jumps to what the visitor approved, once the new version is in the store.
        jump.current = { decisionId: result.decision_id, version: result.version, until: Date.now() + JUMP_WINDOW_MS };
        sync(store.getState());
      }
    } catch (err) {
      keep = !(err instanceof ApiError && err.status === 404);
      say(reviewFailureReply(err));
    } finally {
      if (!keep) {
        setHidden((h) => new Set(h).add(ghostId));
        seen.current.delete(ghostId);
      }
      // Keep the guard for a resolved ghost, so its stream event adds no second reply.
      if (keep) reviewingRef.current.delete(ghostId);
      if (alive.current) setReviewing(new Set(reviewingRef.current));
    }
  }, [api, say, store, sync]);

  return { entries, prompts, pending, reviewing, sending, send, review, retry };
}
