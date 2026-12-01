"use client";

import { useGraphActions, useGraphStore, useNewVersionAvailable } from "../../lib/store";
import styles from "./badge.module.css";

/**
 * "New version available": a decision changed while the visitor had something selected and the
 * change was not their own approval, so the view stayed put (DECISIONS.md "UI behavior",
 * ACCEPTANCE.md Script B step 4). Show moves the selection and the graph to the new version.
 */
export function NewVersionBadge() {
  const nva = useNewVersionAvailable();
  const title = useGraphStore((s) => (nva ? (s.decisions[nva.decisionId]?.title ?? nva.decisionId) : null));
  const { showNewVersion, dismissNewVersion } = useGraphActions();
  if (!nva) return null;
  return (
    <div
      className={styles.badge}
      role="status"
      data-testid="new-version-badge"
      data-decision-id={nva.decisionId}
      data-version={nva.version}
      // Remount on every new offer so the arrival animation runs again.
      key={`${nva.decisionId}@${nva.version}`}
    >
      <span className={styles.dot} aria-hidden="true" />
      <span className={styles.text}>
        New version available: <b>{title}</b> <span className={styles.num}>v{nva.version}</span>
      </span>
      <span className={styles.actions}>
        <button type="button" className={styles.show} onClick={showNewVersion}>
          Show
        </button>
        <button type="button" className={styles.dismiss} onClick={dismissNewVersion} aria-label="Dismiss new version notice">
          ×
        </button>
      </span>
    </div>
  );
}
