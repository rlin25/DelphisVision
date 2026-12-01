"use client";

import { useState } from "react";
import { useDecisionVersions, useGraphActions, useSelectedDecision, useSelection } from "../../lib/store";
import { shortDate, versionState } from "./format";
import styles from "./panels.module.css";

const EDGE_PCT = 4;

/**
 * The bottom strip: the selected decision's versions on a time axis that ends at "now". Each dot
 * selects its version.
 */
export function TimelinePanel({ now }: { now?: number }) {
  const [mountedAt] = useState(() => Date.now());
  const decision = useSelectedDecision();
  const selection = useSelection();
  const versions = useDecisionVersions(decision?.decision_id);
  const { select } = useGraphActions();

  if (!decision || versions.length === 0) {
    return (
      <div className={styles.timeline} data-testid="timeline-panel">
        <div className={styles.heading}>Timeline</div>
        <p className={styles.muted}>Select a decision to see its versions over time.</p>
      </div>
    );
  }

  const times = versions.map((v) => Date.parse(v.created_at));
  const start = Math.min(...times);
  const end = Math.max(now ?? mountedAt, ...times);
  const span = Math.max(end - start, 1);
  const at = (t: number) => `${EDGE_PCT + ((t - start) / span) * (100 - 2 * EDGE_PCT)}%`;
  const days = Math.round((end - start) / 86_400_000);

  return (
    <div className={styles.timeline} data-testid="timeline-panel" data-decision-id={decision.decision_id}>
      <div className={styles.heading}>
        Timeline · {decision.title} · <span className={styles.num}>{days} days</span>
      </div>
      <ol className={styles.axis} aria-label={`Versions of ${decision.title}`}>
        {versions.map((v, i) => {
          const state = versionState(decision, v);
          const current = selection?.version === v.version;
          return (
            <li key={v.version} className={styles.tick} style={{ left: at(times[i]) }}>
              <button
                type="button"
                className={`${styles.dot} ${styles[`dot_${state}`]} ${current ? styles.dotSelected : ""}`}
                aria-label={`Version ${v.version}, ${shortDate(v.created_at)}, ${state}`}
                aria-current={current ? "true" : undefined}
                onClick={() => select(decision.decision_id, v.version)}
              />
              <span className={styles.tickLabel}>
                <span className={styles.num}>v{v.version}</span> {shortDate(v.created_at)}
              </span>
            </li>
          );
        })}
        <li className={styles.tick} style={{ left: at(end) }} aria-label="now">
          <span className={`${styles.dot} ${styles.dotNow}`} />
          <span className={`${styles.tickLabel} ${styles.nowLabel}`}>now</span>
        </li>
      </ol>
    </div>
  );
}
