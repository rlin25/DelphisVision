"use client";

import type { DetailState } from "../../lib/detail";
import { useEvidence, useSelectedDecision, useSelectedVersion } from "../../lib/store";
import styles from "./panels.module.css";

interface Quote {
  text?: string;
  source_message_id?: string;
}

type View =
  | { kind: "loading" }
  | { kind: "gathering" }
  | { kind: "unavailable" }
  | { kind: "ready"; quotes: Quote[]; reconciled?: boolean | null };

/**
 * Evidence behind the selected version: the quotes from GET /decisions/{id}, replaced by a live
 * `evidence.ready` from the store when it is for this version. A version the detail does not know
 * yet (it just arrived) is still gathering.
 */
export function EvidencePanel({ detail }: { detail: DetailState }) {
  const decision = useSelectedDecision();
  const version = useSelectedVersion();
  const live = useEvidence(decision?.decision_id);
  if (!decision || !version) return null;

  let view: View;
  const entry = detail.detail?.evidence?.find((e) => e.version === version.version);
  if (live && live.version === version.version) view = { kind: "ready", quotes: live.quotes, reconciled: live.reconciled };
  else if (entry?.status === "ready") view = { kind: "ready", quotes: entry.quotes ?? [], reconciled: entry.reconciled };
  else if (entry) view = { kind: entry.status };
  else if (!detail.detail && detail.status === "loading") view = { kind: "loading" };
  else if (detail.status === "error") view = { kind: "unavailable" };
  else view = { kind: "gathering" };

  const speaker = detail.detail?.people?.find((p) => p.person_id === version.author_id)?.name;
  return (
    <section className={styles.section} data-testid="evidence-panel" data-decision-id={decision.decision_id} aria-label="Evidence" aria-busy={view.kind === "loading" || view.kind === "gathering"}>
      <h3 className={styles.heading}>
        Evidence · <span className={styles.num}>v{version.version}</span>
      </h3>
      {view.kind === "loading" && <div className={styles.skeleton} aria-label="Loading evidence" />}
      {view.kind === "gathering" && (
        <div className={styles.gathering}>
          <div className={styles.skeleton} />
          <span className={styles.muted}>gathering evidence</span>
        </div>
      )}
      {view.kind === "unavailable" && <p className={styles.muted}>Evidence unavailable.</p>}
      {view.kind === "ready" && (
        <>
          {view.reconciled === false && <p className={styles.flag}>⚑ Memory and records disagree</p>}
          {view.quotes.length === 0 ? (
            <p className={styles.muted}>No quotes recorded for this version.</p>
          ) : (
            <ul className={styles.quotes}>
              {view.quotes.map((q, i) => (
                <li key={`${q.source_message_id ?? ""}:${i}`}>
                  <q className={styles.quote}>{q.text}</q>
                  <span className={styles.meta}>
                    {speaker ?? "Unknown speaker"}
                    {q.source_message_id ? ` · message ${q.source_message_id.slice(0, 8)}` : ""}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </>
      )}
    </section>
  );
}
