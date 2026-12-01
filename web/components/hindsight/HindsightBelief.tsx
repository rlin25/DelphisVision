"use client";

import { useDecisionDetail } from "../../lib/detail";
import { useEvidence, useSelectedDecision } from "../../lib/store";
import styles from "./hindsight.module.css";
import { beliefText } from "./text";

/**
 * "Hindsight's current belief" (DESIGN-BRIEF "Hindsight stays visible", item 2): the consolidated
 * observation text from GET /decisions/{id} (`evidence[].observation`, stored when evidence turns
 * ready), below the Postgres provenance chain, with a small neutral Hindsight label.
 *
 * Shown only when a belief exists, or as a "gathering" state while the current version is being
 * consolidated (a cloned visitor bank may have none until the first revision). It fetches its own
 * detail keyed on the store's `evidence.ready`, so the block appears as soon as consolidation lands.
 */
export function HindsightBelief() {
  const decision = useSelectedDecision();
  const live = useEvidence(decision?.decision_id);
  const current = decision?.current_version ?? 0;
  const liveVersions = live ? Object.keys(live).map(Number) : [];
  const liveLatest = liveVersions.length ? Math.max(...liveVersions) : undefined;
  const { detail } = useDecisionDetail(decision?.decision_id, `${current}:${liveLatest ?? "-"}`);
  if (!decision || !detail || detail.decision.decision_id !== decision.decision_id) return null;

  const evidence = detail.evidence ?? []; // newest version first
  const belief = evidence.find((e) => e.status === "ready" && e.observation?.trim());
  const consolidating =
    evidence.find((e) => e.version === current)?.status === "gathering" && live?.[current] === undefined;
  if (!belief && !consolidating) return null;

  return (
    <section className={styles.belief} data-testid="hindsight-belief" aria-label="Hindsight's current belief" aria-busy={consolidating}>
      <h3 className={styles.heading}>
        Hindsight&rsquo;s current belief <span className={styles.label}>Hindsight</span>
      </h3>
      {belief?.observation ? (
        <>
          <p className={styles.text} data-testid="hindsight-belief-text">
            {beliefText(belief.observation)}
          </p>
          <p className={styles.meta}>
            consolidated from <span className={styles.num}>v{belief.version}</span>
            {consolidating && (
              <>
                {" "}· consolidating <span className={styles.num}>v{current}</span>
              </>
            )}
          </p>
        </>
      ) : (
        <div className={styles.gathering}>
          <div className={styles.skeleton} />
          <span className={styles.meta}>gathering · Hindsight is consolidating</span>
        </div>
      )}
    </section>
  );
}
