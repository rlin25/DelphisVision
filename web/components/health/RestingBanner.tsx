"use client";

import { useHealthPolling, useHealthState } from "./healthStore";
import styles from "./health.module.css";

/**
 * "The demo is resting" (DV-076): shown across the page while GET /health says `demo_state` is
 * `resting` (the synthetic check failed twice in a row, or Postgres or Redis is down). It keeps the
 * shared health poll running, so the page returns to normal by itself after the next pass.
 */
export function RestingBanner() {
  useHealthPolling();
  const resting = useHealthState((s) => s.report?.demo_state === "resting");
  if (!resting) return null;
  return (
    <div className={styles.resting} role="status" data-testid="resting-banner">
      <span className={styles.restingMark} aria-hidden="true" />
      <strong>The demo is resting.</strong>
      <span>Our self-check failed, so new visits are paused. It comes back on its own shortly.</span>
    </div>
  );
}
