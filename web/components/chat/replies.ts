// What the chat says, in one place: system replies for message outcomes, review results and
// ghost resolutions, plus the countdown format. Pure functions, no React.
import type { ApiErrorBody, Decision, Ghost, ReviewResult } from "../../lib/api/client";
import { ApiError, retryAfterSeconds } from "../../lib/api/client";
import type { GhostResolution } from "../../lib/store";

/** contracts/config.yaml classifier.max_message_chars. */
export const MAX_MESSAGE_CHARS = 500;
/** contracts/config.yaml review.max_pending_ghosts_per_sandbox. */
export const MAX_PENDING_GHOSTS = 8;

/**
 * Shape cue for each reply (DESIGN-BRIEF rule 4: status is never color alone). The glyph is drawn
 * next to the text and the border style changes with the tone.
 */
export type Tone = "info" | "proposal" | "success" | "rejected" | "expired" | "warning" | "error";

export const TONE_GLYPH: Record<Tone, string> = {
  info: "›",
  proposal: "◇",
  success: "✓",
  rejected: "✕",
  expired: "◌",
  warning: "▲",
  error: "!",
};

/** Reply text: plain strings and emphasized names (decision titles). */
export type Segment = string | { strong: string };

export interface Reply {
  tone: Tone;
  body: Segment[];
}

const reply = (tone: Tone, ...body: Segment[]): Reply => ({ tone, body });

/** The decision a ghost would change, or the title it would create. */
export function ghostSubject(ghost: Ghost, target: Decision | null): string {
  if (ghost.kind === "new_decision") return ghost.proposed_title ?? "a new decision";
  return target?.title ?? ghost.target_decision_id ?? "a decision";
}

/** The version the ghost would become: "v4", or null for a new decision. */
export function proposedVersion(ghost: Ghost, target: Decision | null): number | null {
  if (ghost.kind === "new_decision") return null;
  const base = ghost.base_version ?? target?.current_version;
  return base ? base + 1 : null;
}

/** The reply when a message the visitor sent became a ghost. */
export function proposalReply(ghost: Ghost, target: Decision | null): Reply {
  const subject = { strong: ghostSubject(ghost, target) };
  const competing = (ghost.competing_with ?? []).length
    ? " Another pending proposal competes for the same decision; approving one retires the other."
    : "";
  switch (ghost.kind) {
    case "revision":
      return reply("proposal", "Looks like a change to ", subject, `. I've drafted a proposal for you to review.${competing}`);
    case "cancellation":
      return reply("proposal", "Looks like you want to withdraw ", subject, `. Review the proposal below.${competing}`);
    default:
      return ghost.proposed_title
        ? reply("proposal", "Looks like a new decision: ", subject, ". Review the proposal below.")
        : reply("proposal", "Looks like a new decision. Review the proposal below.");
  }
}

export const NOT_A_DECISION = reply("info", "That didn't look like a decision, so nothing changed.");
export const PENDING_CAP = reply(
  "warning",
  `You have ${MAX_PENDING_GHOSTS} proposals waiting. Review pending items first, then send it again.`,
);
export const COULD_NOT_PROCESS = reply("error", "Couldn't process that message, try again.");
export const STILL_WAITING = reply(
  "info",
  "No answer for that one yet. If it was a decision, a proposal will still appear here.",
);
export const RETRYING = reply("info", "Trying that message again…");

/** The reply when POST /messages (or a retry) was refused. */
export function refusalReply(err: unknown): Reply {
  if (!(err instanceof ApiError)) {
    return reply("error", "Couldn't reach the demo. Check your connection and try again.");
  }
  const code: ApiErrorBody["code"] | undefined = err.body?.code;
  const wait = retryAfterSeconds(err);
  if (err.status === 413 || code === "too_long") {
    return reply("warning", `Messages are limited to ${MAX_MESSAGE_CHARS} characters. Try a shorter one.`);
  }
  if (code === "at_capacity") {
    return reply(
      "warning",
      "The demo is at capacity, so new messages are paused. You can still explore the graph and review pending proposals.",
    );
  }
  if (code === "resting" || err.status === 503) {
    return reply("warning", "The demo is resting for a moment. Try again shortly.");
  }
  if (err.status === 429) {
    return reply("warning", wait ? `Slow down a little. Try again in ${wait} s.` : "Slow down a little, then try again.");
  }
  return reply("error", "Couldn't send that message, try again.");
}

export interface ReviewContext {
  ghost: Ghost;
  target: Decision | null;
}

/** The reply for a POST /reviews result (200 or 409). */
export function reviewReply(result: ReviewResult, { ghost, target }: ReviewContext): Reply {
  const subject = { strong: ghostSubject(ghost, target) };
  switch (result.result) {
    case "applied":
      if (ghost.kind === "cancellation") return reply("success", "Approved. ", subject, " is withdrawn; its history stays.");
      if (ghost.kind === "new_decision") return reply("success", "Approved. ", subject, " is now in the log.");
      return reply(
        "success",
        "Approved. ",
        subject,
        result.version ? ` is now version ${result.version}.` : " is updated.",
      );
    case "rejected":
      return reply("rejected", "Rejected. Nothing changed.");
    case "expired":
      return reply("expired", "That proposal expired, never reviewed. Nothing changed.");
    case "lost_to_competing":
      return reply("rejected", "That proposal lost to a competing one that was approved first. Nothing else changed.");
    case "target_moved":
      return reply("warning", subject, " changed after this was proposed, so it wasn't applied. Send the change again.");
    case "duplicate":
      return reply("info", "That proposal was already reviewed.");
    default:
      return reply("warning", "Someone already reviewed that proposal.");
  }
}

/** The reply when a review request failed outright (not a ReviewResult). */
export function reviewFailureReply(err: unknown): Reply {
  if (err instanceof ApiError && err.status === 404) return reply("expired", "That proposal no longer exists.");
  if (err instanceof ApiError && err.status === 429) {
    const wait = retryAfterSeconds(err);
    return reply("warning", wait ? `Too many clicks. Try again in ${wait} s.` : "Too many clicks. Try again in a moment.");
  }
  return reply("error", "Couldn't send that review. Try again.");
}

/** The reply when a ghost the chat showed was resolved by someone else (Slack, the sweep). */
export function resolutionReply(why: GhostResolution, ghost: Ghost, target: Decision | null): Reply {
  const subject = { strong: ghostSubject(ghost, target) };
  switch (why) {
    case "approved":
      return reply("success", "The proposal for ", subject, " was approved.");
    case "rejected":
      return reply("rejected", "The proposal for ", subject, " was rejected. Nothing changed.");
    case "expired_never_reviewed":
      return reply("expired", "The proposal for ", subject, " expired, never reviewed. Nothing changed.");
    case "lost_to_competing":
      return reply("rejected", "The proposal for ", subject, " lost to a competing one.");
    case "target_moved":
      return reply("warning", "The proposal for ", subject, " no longer applies: the decision changed first.");
  }
}

/** Milliseconds left before `expiresAt` (never negative). */
export function msLeft(expiresAt: string, now: number): number {
  const t = Date.parse(expiresAt);
  return Number.isFinite(t) ? Math.max(0, t - now) : 0;
}

/** "9:41" for a countdown; seconds round up so 0:00 means expired. */
export function formatCountdown(ms: number): string {
  const total = Math.ceil(ms / 1000);
  const m = Math.floor(total / 60);
  const s = total % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

/** "9 minutes 41 seconds", for screen readers. */
export function spokenCountdown(ms: number): string {
  const total = Math.ceil(ms / 1000);
  const m = Math.floor(total / 60);
  const s = total % 60;
  const parts = [];
  if (m) parts.push(`${m} minute${m === 1 ? "" : "s"}`);
  if (s || !m) parts.push(`${s} second${s === 1 ? "" : "s"}`);
  return parts.join(" ");
}

/** The ghost's "why this one" line (DESIGN-BRIEF "Hindsight stays visible"), or null. */
export function matchLine(ghost: Ghost, versionsOfTarget: number): string | null {
  if (ghost.candidate_source === "recall" && ghost.target_decision_id) {
    return `Hindsight matched ${ghost.target_decision_id}${versionsOfTarget ? ` · ${versionsOfTarget} version${versionsOfTarget === 1 ? "" : "s"}` : ""}`;
  }
  if (ghost.candidate_source === "all_active") return "Matched from all active decisions";
  return null;
}
