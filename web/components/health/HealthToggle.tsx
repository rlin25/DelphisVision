"use client";

import { useState } from "react";
import { DegradedBadge } from "./DegradedBadge";
import { HealthPanel } from "./HealthPanel";
import styles from "./health.module.css";

/**
 * A compact mount for the drawer until DV-068's header has slots: the DegradedBadge when
 * something is degraded, and a "System health" toggle that opens the HealthPanel in place.
 */
export function HealthToggle() {
  const [open, setOpen] = useState(false);
  return (
    <div className={styles.toggleWrap} data-testid="health-toggle">
      <div className={styles.toggleBar}>
        <button
          type="button"
          className={styles.toggle}
          aria-expanded={open}
          aria-controls="dv-health-panel"
          onClick={() => setOpen((o) => !o)}
        >
          {open ? "Hide system health" : "System health"}
        </button>
        <DegradedBadge onClick={() => setOpen(true)} />
      </div>
      {open && (
        <div id="dv-health-panel">
          <HealthPanel />
        </div>
      )}
    </div>
  );
}
