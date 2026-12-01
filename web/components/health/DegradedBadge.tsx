"use client";

import { useHealth } from "../../lib/store";
import { degradedSentence } from "./format";
import { mergedLevel, useHealthPolling, useHealthState, type Level, type LiveComponent } from "./healthStore";
import styles from "./health.module.css";

const COMPONENTS: LiveComponent[] = ["memory_layer", "model_provider", "queue"];

/** What is degraded right now, worst first: [component, level] pairs. */
export function useDegraded(): [LiveComponent, Exclude<Level, "ok">][] {
  useHealthPolling();
  const health = useHealthState((s) => s);
  const live = useHealth() as Partial<Record<LiveComponent, Level>>;
  const out: [LiveComponent, Exclude<Level, "ok">][] = [];
  for (const c of COMPONENTS) {
    const level = mergedLevel(c, health, live);
    if (level === "slow" || level === "down") out.push([c, level]);
  }
  return out.sort((a, b) => (a[1] === b[1] ? 0 : a[1] === "down" ? -1 : 1));
}

/**
 * Header badge (DV-075): "Memory layer is slow" and the like while a component is degraded,
 * nothing otherwise. Neutral styling with a shape cue; gold stays with ghosts. `onClick` lets a
 * header open the HealthPanel.
 */
export function DegradedBadge({ onClick }: { onClick?: () => void }) {
  const degraded = useDegraded();
  if (degraded.length === 0) return null;
  const [component, level] = degraded[0];
  const more = degraded.length - 1;
  const text = `${degradedSentence(component, level)}${more > 0 ? ` (+${more})` : ""}`;
  const title = degraded.map(([c, l]) => degradedSentence(c, l)).join(". ");
  const content = (
    <>
      <span className={styles.mark} aria-hidden="true" />
      {text}
    </>
  );
  return onClick ? (
    <button
      type="button"
      className={styles.badge}
      data-level={level}
      data-testid="degraded-badge"
      title={title}
      onClick={onClick}
    >
      {content}
    </button>
  ) : (
    <span className={styles.badge} role="status" data-level={level} data-testid="degraded-badge" title={title}>
      {content}
    </span>
  );
}
