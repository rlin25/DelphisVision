"use client";

import { useCallback } from "react";
import { graphStore, useGraphActions, useGraphStore, useSelection } from "../../lib/store";
import { samePlace, useView, viewStore } from "../../lib/view";
import styles from "./panels.module.css";

/**
 * A jump from the drawer (a Provenance entry): selects the target, opens its details and pans the
 * graph to it, remembering where it came from for the "← Back to …" link.
 */
export function useJump(): (decisionId: string, version?: number) => void {
  const { navigate } = useGraphActions();
  return useCallback(
    (decisionId, version) => {
      const from = graphStore.getState().selection;
      navigate(decisionId, version);
      const to = graphStore.getState().selection;
      if (from && to) viewStore.getState().pushJump(from, to);
    },
    [navigate],
  );
}

/**
 * "← Back to Pricing tiers (D-004)": shown while the selection is still where the newest jump
 * landed. Selecting something else another way drops the trail.
 */
export function BackLink() {
  const selection = useSelection();
  const last = useView((s) => s.history[s.history.length - 1]);
  const title = useGraphStore((s) => (last ? s.decisions[last.from.decisionId]?.title : undefined));
  const { navigate } = useGraphActions();
  if (!last || !samePlace(last.to, selection)) return null;
  const { from } = last;
  const sameDecision = from.decisionId === selection?.decisionId;
  return (
    <button
      type="button"
      className={styles.backLink}
      data-testid="back-link"
      onClick={() => {
        viewStore.getState().popJump();
        navigate(from.decisionId, from.version);
      }}
    >
      ← Back to {sameDecision ? `v${from.version}` : (title ?? from.decisionId)}{" "}
      <span className={styles.num}>
        ({from.decisionId}
        {sameDecision ? "" : ` v${from.version}`})
      </span>
    </button>
  );
}
