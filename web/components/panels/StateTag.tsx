"use client";

import { isActive, useFilter, useView, type VersionState } from "../../lib/view";
import { STATE_LABEL } from "./format";
import styles from "./panels.module.css";

/**
 * The drawer's "Active · v1" tag. Clicking it highlights every version in that state across the
 * graph (or clears it when already on), like the status chips in the filter bar.
 */
export function StateTag({ state, version }: { state: VersionState; version: number }) {
  const filter = useFilter();
  const toggle = useView((s) => s.toggleFilter);
  const f = { kind: "state", state } as const;
  const on = isActive(filter, f);
  return (
    <button
      type="button"
      className={`${styles.tag} ${styles[`tag_${state}`]} ${styles.tagButton}`}
      aria-pressed={on}
      title={on ? "Clear the highlight" : `Highlight every ${STATE_LABEL[state].toLowerCase()} version`}
      onClick={() => toggle(f)}
    >
      {STATE_LABEL[state]} · <span className={styles.num}>v{version}</span>
    </button>
  );
}
