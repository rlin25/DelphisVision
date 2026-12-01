// Which evidence state one version is in, from GET /decisions/{id} and the live store events.
// Shared by the evidence panel (the selected version) and the provenance chain (every version).
import type { DetailState } from "../../lib/detail";
import type { EvidenceState } from "../../lib/store";

export interface Quote {
  text?: string;
  source_message_id?: string;
}

/** One state of the decision's Hindsight observation (decision_evidence.history). */
export interface HistoryEntry {
  text?: string;
  changed_at?: string | null;
}

export type EvidenceView =
  | { kind: "loading" }
  | { kind: "gathering" }
  | { kind: "unavailable" }
  | { kind: "ready"; quotes: Quote[]; reconciled?: boolean | null; history: HistoryEntry[] };

/**
 * The evidence of `version`. A live `evidence.ready` / `evidence.unavailable` for that version wins
 * (it is newer than any fetched detail); then the detail's entry; a version the detail does not
 * know yet (it just arrived by event) is still gathering.
 */
export function evidenceView(
  detail: DetailState,
  live: Readonly<Record<number, EvidenceState>>,
  version: number,
): EvidenceView {
  const entry = detail.detail?.evidence?.find((e) => e.version === version);
  const history = (entry?.history ?? []) as HistoryEntry[];
  const now = live[version];
  if (now?.status === "ready") return { kind: "ready", quotes: now.quotes, reconciled: now.reconciled, history };
  if (now?.status === "unavailable") return { kind: "unavailable" };
  if (entry?.status === "ready") return { kind: "ready", quotes: entry.quotes ?? [], reconciled: entry.reconciled, history };
  if (entry) return { kind: entry.status };
  if (!detail.detail && detail.status === "loading") return { kind: "loading" };
  if (detail.status === "error") return { kind: "unavailable" };
  return { kind: "gathering" };
}

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-/i;

/**
 * How a quote's source reads: "message 4c1f6a2e" for a chat message (first block of its UUID),
 * "message <ts>" for a Slack message, "seed record" for seeded history with no message.
 */
export function sourceRef(sourceMessageId: string | null | undefined): string {
  if (!sourceMessageId) return "seed record";
  return `message ${UUID_RE.test(sourceMessageId) ? sourceMessageId.slice(0, 8) : sourceMessageId}`;
}
