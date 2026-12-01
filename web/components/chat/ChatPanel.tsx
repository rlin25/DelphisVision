"use client";
// DV-065: the simulated team chat in the left column (DESIGN-BRIEF "Layout"): transcript with
// system replies, pending proposal cards with a countdown and Approve / Reject, suggested-prompt
// chips and the message box. Reads the graph store; writes only through the API.
import { useEffect, useMemo, useRef, useState, type FormEvent, type KeyboardEvent } from "react";
import { useStore } from "zustand";
import { createApiClient, type Ghost } from "../../lib/api/client";
import { graphStore, type GraphStore } from "../../lib/store";
import { reopensIn, useUsageLoading, useVisitorUsage, type VisitorUsage } from "../health";
import {
  MAX_MESSAGE_CHARS,
  TONE_GLYPH,
  formatCountdown,
  ghostSubject,
  matchLine,
  msLeft,
  proposedVersion,
  spokenCountdown,
  type Segment,
} from "./replies";
import { useChat, type ChatApi, type ChatEntry } from "./useChat";
import styles from "./chat.module.css";

export interface ChatPanelProps {
  /** API calls (defaults to the app's client at /delphisvision/api/v1). Tests pass a mock. */
  api?: ChatApi;
  /** Defaults to the app's graph store. The panel never connects it; the page does. */
  store?: GraphStore;
  /** Show these instead of the prompts from POST /session. */
  suggestedPrompts?: string[];
  /** Delays between "how did my message end?" checks (see useChat). */
  checkDelaysMs?: number[];
}

/** The ticking clock for countdowns: Date.now(), refreshed every second while mounted. */
function useNow(intervalMs = 1000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), intervalMs);
    return () => clearInterval(id);
  }, [intervalMs]);
  return now;
}

function Text({ body }: { body: Segment[] }) {
  return (
    <>
      {body.map((seg, i) => (typeof seg === "string" ? seg : <strong key={i}>{seg.strong}</strong>))}
    </>
  );
}

function Entry({ entry, onRetry }: { entry: ChatEntry; onRetry: (messageId: string) => void }) {
  if (entry.kind === "user") {
    return (
      <li className={styles.user} data-state={entry.state}>
        <span className={styles.author}>You</span>
        {entry.text}
        {entry.state === "sending" && <span className={styles.meta}> · sending…</span>}
        {entry.state === "refused" && <span className={styles.meta}> · not sent</span>}
      </li>
    );
  }
  const { tone, body } = entry.reply;
  return (
    <li className={styles.system} data-tone={tone} role="status">
      <span className={styles.glyph} aria-hidden>
        {TONE_GLYPH[tone]}
      </span>
      <span>
        <Text body={body} />
        {entry.retry && entry.retry.state !== "done" && (
          <button
            type="button"
            className={styles.btn}
            disabled={entry.retry.state === "busy"}
            onClick={() => onRetry(entry.retry!.messageId)}
          >
            {entry.retry.state === "busy" ? "Retrying…" : "Retry"}
          </button>
        )}
      </span>
    </li>
  );
}

interface CardProps {
  ghost: Ghost;
  store: GraphStore;
  busy: boolean;
  now: number;
  onReview: (ghostId: string, action: "approve" | "reject") => void;
}

function PendingCard({ ghost, store, busy, now, onReview }: CardProps) {
  const target = useStore(store, (s) => (ghost.target_decision_id ? (s.decisions[ghost.target_decision_id] ?? null) : null));
  const versionCount = useStore(store, (s) =>
    ghost.target_decision_id ? (s.versions[ghost.target_decision_id]?.length ?? 0) : 0,
  );
  const left = msLeft(ghost.expires_at, now);
  const expired = left <= 0;
  const urgent = !expired && left <= 60_000;
  const v = proposedVersion(ghost, target);
  const label =
    ghost.kind === "new_decision" ? "New decision" : ghost.kind === "cancellation" ? `Withdrawal · v${v ?? "?"}` : `Proposed · v${v ?? "?"}`;
  const subject = ghostSubject(ghost, target);
  const why = matchLine(ghost, versionCount);
  const competing = (ghost.competing_with ?? []).length > 0;
  return (
    <article
      className={styles.card}
      data-ghost-id={ghost.ghost_id}
      data-expired={expired || undefined}
      aria-label={`Pending proposal for ${subject}`}
    >
      <header className={styles.cardHead}>
        <span className={styles.cardLabel}>{label}</span>
        {competing && <span className={styles.competing}>◇◇ competing</span>}
      </header>
      <div className={styles.cardTitle}>{subject}</div>
      {ghost.proposed_text && <p className={styles.cardText}>{ghost.proposed_text}</p>}
      {why && <p className={styles.why}>{why}</p>}
      {ghost.adversary_challenge && (
        <p className={styles.challenge}>
          <span className={styles.challengeLabel}>Challenge</span> {ghost.adversary_challenge}
        </p>
      )}
      <div className={styles.row}>
        <button
          type="button"
          className={`${styles.btn} ${styles.approve}`}
          disabled={busy || expired}
          onClick={() => onReview(ghost.ghost_id, "approve")}
        >
          Approve
        </button>
        <button
          type="button"
          className={styles.btn}
          disabled={busy || expired}
          onClick={() => onReview(ghost.ghost_id, "reject")}
        >
          Reject
        </button>
        <span
          className={styles.countdown}
          data-urgent={urgent || undefined}
          role="timer"
          aria-label={expired ? "Expired" : `Expires in ${spokenCountdown(left)}`}
        >
          {expired ? "◌ expired" : `${urgent ? "▲ " : ""}expires in ${formatCountdown(left)}`}
        </span>
      </div>
    </article>
  );
}

/**
 * The meter's warning above the message box (DV-077, ACCEPTANCE.md Script A step 8): near the cap,
 * how much is left; at capacity, why the box is paused and what still works. Never an error.
 */
function CapacityNotice({ meter }: { meter: VisitorUsage }) {
  if (meter.state === "near_cap") {
    const left = meter.usage?.messages_remaining_estimate;
    return (
      <p className={styles.notice} data-state="near_cap" role="status" data-testid="capacity-notice">
        <span className={styles.glyph} aria-hidden>
          ▲
        </span>
        <span>
          {left !== undefined
            ? `You're near this visit's usage cap: about ${left} ${left === 1 ? "message" : "messages"} left.`
            : "You're near this visit's usage cap. A few more messages, then the demo pauses new ones."}
        </span>
      </p>
    );
  }
  if (meter.state !== "at_capacity") return null;
  return (
    <div className={styles.notice} data-state="at_capacity" role="status" data-testid="capacity-notice">
      <span className={styles.glyph} aria-hidden>
        ■
      </span>
      <span>
        <strong className={styles.noticeTitle}>The demo is at capacity</strong>
        {meter.capScope === "global"
          ? ` for today, so new messages are paused. They open again ${reopensIn(meter.reopensAt)}.`
          : ". This visit has used its share of the model budget, so new messages are paused."}{" "}
        You can still explore the graph and review pending proposals.
      </span>
    </div>
  );
}

/** The chat column. Self-contained: drop it into the page's left slot. */
export function ChatPanel({ api, store = graphStore, suggestedPrompts, checkDelaysMs }: ChatPanelProps) {
  const client = useMemo<ChatApi>(() => api ?? createApiClient(), [api]);
  const chat = useChat({ api: client, store, suggestedPrompts, checkDelaysMs });
  const now = useNow();
  useUsageLoading(store);
  const meter = useVisitorUsage(store);
  const capped = meter.state === "at_capacity";
  const [draft, setDraft] = useState("");
  const endRef = useRef<HTMLLIElement>(null);

  useEffect(() => {
    endRef.current?.scrollIntoView?.({ block: "end" });
  }, [chat.entries.length]);

  const submit = async (e?: FormEvent) => {
    e?.preventDefault();
    if (await chat.send(draft)) setDraft("");
  };
  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      void submit();
    }
  };

  return (
    <section className={styles.panel} aria-label="Team chat" data-testid="chat-panel">
      <h2 className={styles.heading}>Team chat (simulated)</h2>
      <ol className={styles.transcript} aria-live="polite">
        {chat.entries.length === 0 && (
          <li className={styles.hint}>
            Type a change to a past decision, or pick a suggestion below. Every change waits for your review.
          </li>
        )}
        {chat.entries.map((entry) => (
          <Entry key={entry.id} entry={entry} onRetry={(id) => void chat.retry(id)} />
        ))}
        <li ref={endRef} aria-hidden className={styles.end} />
      </ol>
      {chat.pending.length > 0 && (
        <div className={styles.pending} role="region" aria-label="Pending proposals">
          {chat.pending.map((g) => (
            <PendingCard
              key={g.ghost_id}
              ghost={g}
              store={store}
              now={now}
              busy={chat.reviewing.has(g.ghost_id)}
              onReview={(id, action) => void chat.review(id, action)}
            />
          ))}
        </div>
      )}
      {chat.prompts.length > 0 && (
        <ul className={styles.chips} aria-label="Suggested prompts">
          {chat.prompts.map((p) => (
            <li key={p}>
              <button type="button" className={styles.chip} disabled={chat.sending || capped} onClick={() => void chat.send(p)}>
                {p}
              </button>
            </li>
          ))}
        </ul>
      )}
      <CapacityNotice meter={meter} />
      <form className={styles.form} onSubmit={submit}>
        <textarea
          className={styles.input}
          aria-label="Message"
          disabled={capped}
          placeholder={
            capped ? "Messages are paused: the demo is at capacity" : `Type a decision change… (${MAX_MESSAGE_CHARS} characters)`
          }
          maxLength={MAX_MESSAGE_CHARS}
          rows={2}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={onKeyDown}
        />
        <div className={styles.formRow}>
          <span className={styles.meta} aria-live="off">
            {draft.length}/{MAX_MESSAGE_CHARS}
          </span>
          <button type="submit" className={styles.btn} disabled={chat.sending || capped || !draft.trim()}>
            {chat.sending ? "Sending…" : "Send"}
          </button>
        </div>
      </form>
    </section>
  );
}
