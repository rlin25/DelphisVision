// Graph event envelope and payloads, mirroring contracts/events.schema.json (the SSE data field).
// The schema is JSON Schema, not OpenAPI, so these types are written by hand; keep them in step.
import type { Team } from "../api/client";

export type GhostKind = "new_decision" | "revision" | "cancellation";

export interface DecisionPayload {
  decision_id: string;
  title: string;
  team: Team;
  version: number;
  owner?: string | null;
  source_message_id?: string;
}

export interface RevisedPayload {
  decision_id: string;
  version: number;
  previous_version: number;
  text: string;
  ghost_id: string;
  confidence?: number;
  source_message_id?: string;
}

export interface WithdrawnPayload {
  decision_id: string;
  version: number;
  ghost_id: string;
  source_message_id?: string;
}

export interface GhostPayload {
  ghost_id: string;
  kind: GhostKind;
  target_decision_id?: string | null;
  message_id: string;
  base_version?: number | null;
  proposed_text?: string;
  proposed_title?: string | null;
  proposed_team?: Team | null;
  confidence: number;
  competing_with?: string[];
  expires_at: string;
  /** How the target was found (DV-078): "recall" means Hindsight matched it. */
  candidate_source?: "recall" | "all_active" | null;
  candidate_matches?: { decision_id: string; rank: number; current_version?: number }[] | null;
}

export type GhostResolution =
  | "approved"
  | "rejected"
  | "expired_never_reviewed"
  | "lost_to_competing"
  | "target_moved";

export interface GhostResolvedPayload {
  ghost_id: string;
  reason: Exclude<GhostResolution, "approved">;
}

export interface AdversaryPayload {
  ghost_id: string;
  challenge: string;
}

export interface EvidenceQuote {
  text: string;
  source_message_id: string;
}

export interface EvidencePayload {
  decision_id: string;
  /** The version the evidence is for. Older servers leave it out: then it is the current one. */
  version?: number;
  quotes: EvidenceQuote[];
  reconciled?: boolean;
}

/** The evidence of one version will not arrive (retain or consolidation gave up). */
export interface EvidenceUnavailablePayload {
  decision_id: string;
  version: number;
}

export interface FailedPayload {
  message_id: string;
  reason: "timeout" | "memory_layer_down" | "model_error";
  retryable?: boolean;
}

export interface UsagePayload {
  used: number;
  limit: number;
  state: "ok" | "near_cap" | "at_capacity";
}

export type HealthComponent = "memory_layer" | "model_provider" | "queue";

export interface DegradedPayload {
  component: HealthComponent;
  state: "ok" | "slow" | "down";
}

export interface ResyncPayload {
  reason: "stream_trimmed" | "sandbox_reprovisioned";
}

export interface PayloadByType {
  "decision.created": DecisionPayload;
  "decision.revised": RevisedPayload;
  "decision.withdrawn": WithdrawnPayload;
  "ghost.proposed": GhostPayload;
  "ghost.competing": GhostPayload;
  "ghost.rejected": GhostResolvedPayload;
  "ghost.expired": GhostResolvedPayload;
  "adversary.challenge": AdversaryPayload;
  "evidence.ready": EvidencePayload;
  "evidence.unavailable": EvidenceUnavailablePayload;
  "message.failed": FailedPayload;
  "usage.updated": UsagePayload;
  "system.degraded": DegradedPayload;
  "system.resync": ResyncPayload;
}

export type EventType = keyof PayloadByType;

export const EVENT_TYPES: readonly EventType[] = [
  "decision.created",
  "decision.revised",
  "decision.withdrawn",
  "ghost.proposed",
  "ghost.competing",
  "ghost.rejected",
  "ghost.expired",
  "adversary.challenge",
  "evidence.ready",
  "evidence.unavailable",
  "message.failed",
  "usage.updated",
  "system.degraded",
  "system.resync",
];

interface EnvelopeBase<T extends EventType> {
  event_id: string;
  sandbox_id: string;
  type: T;
  /** event_log.seq: monotonic and gap-free per sandbox. */
  version_counter: number;
  origin: "external" | "system";
  transaction_id: string;
  ts: string;
  /** True when the visitor's own approval caused this event: the view jumps to it. */
  caused_by_visitor?: boolean;
  payload: PayloadByType[T];
}

/** One envelope; narrowing on `type` narrows `payload`. */
export type GraphEvent = { [T in EventType]: EnvelopeBase<T> }[EventType];

/** Parses one SSE data field. Returns null for anything that is not a known envelope. */
export function parseEvent(data: string): GraphEvent | null {
  let raw: unknown;
  try {
    raw = JSON.parse(data);
  } catch {
    return null;
  }
  if (typeof raw !== "object" || raw === null) return null;
  const e = raw as Record<string, unknown>;
  if (
    typeof e.event_id !== "string" ||
    typeof e.sandbox_id !== "string" ||
    typeof e.type !== "string" ||
    !(EVENT_TYPES as readonly string[]).includes(e.type) ||
    typeof e.version_counter !== "number" ||
    !Number.isInteger(e.version_counter) ||
    typeof e.payload !== "object" ||
    e.payload === null
  ) {
    return null;
  }
  return raw as GraphEvent;
}

/** The seq named by an event or stream ID (`N-0` or `N`), or 0 when it is not one. */
export function seqOf(eventId: string | null | undefined): number {
  const m = /^(\d+)(?:-0)?$/.exec(eventId ?? "");
  return m ? Number(m[1]) : 0;
}
