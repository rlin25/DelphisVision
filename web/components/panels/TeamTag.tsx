"use client";

import type { Team } from "../../lib/api/client";
import { isActive, useFilter, useView } from "../../lib/view";
import { TEAM_LABEL } from "./format";
import styles from "./panels.module.css";

/**
 * A team tag in the team's color. Every team tag in the drawer (the decision's own, and each
 * person's in the People panel) is a button that applies that team's highlight, or clears it when
 * it is already on, like the filter bar's chips and the graph's lane labels.
 */
export function TeamTag({ team, className }: { team: Team; className?: string }) {
  const filter = useFilter();
  const toggle = useView((s) => s.toggleFilter);
  const f = { kind: "team", team } as const;
  const on = isActive(filter, f);
  return (
    <button
      type="button"
      className={`${styles.tag} ${styles.tagButton} ${className ?? ""}`.trim()}
      style={{ color: `var(--dv-team-${team})` }}
      aria-pressed={on}
      title={on ? "Clear the highlight" : `Highlight ${TEAM_LABEL[team]} decisions`}
      onClick={() => toggle(f)}
    >
      {TEAM_LABEL[team]}
    </button>
  );
}
