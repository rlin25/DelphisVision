"use client";

import type { DetailState } from "../../lib/detail";
import { useEvidence, useSelectedDecision, useSelectedVersion } from "../../lib/store";
import { evidenceView, sourceRef } from "./evidence";
import styles from "./panels.module.css";

/**
 * Evidence behind the selected version: the quotes from GET /decisions/{id}, replaced by a live
 * `evidence.ready` / `evidence.unavailable` from the store for this version (see evidenceView).
 */
export function EvidencePanel({ detail }: { detail: DetailState }) {
  const decision = useSelectedDecision();
  const version = useSelectedVersion();
  const live = useEvidence(decision?.decision_id);
  if (!decision || !version) return null;

  const view = evidenceView(detail, live, version.version);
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
                  <span className={styles.meta} title={q.source_message_id || undefined}>
                    {speaker ?? "Unknown speaker"} · {sourceRef(q.source_message_id)}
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
