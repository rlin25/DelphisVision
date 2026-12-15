"use client";

import { revisionSequence, useCanReplay, useSequenceRun } from "../../lib/revision";

/**
 * The header's Replay button (DESIGN-BRIEF "Motion"): re-runs the last revision from stored data,
 * with no new chat and no cost. It only starts the presentation sequence; it never calls the API.
 * Disabled until stored data holds a revision to replay.
 */
export function ReplayButton() {
  const canReplay = useCanReplay();
  const run = useSequenceRun();
  return (
    <button
      type="button"
      disabled={!canReplay}
      aria-busy={run?.replay ? true : undefined}
      data-testid="replay-button"
      title={canReplay ? "Replay the last revision (no new chat, no cost)" : "Nothing to replay yet"}
      className="shrink-0 whitespace-nowrap rounded-dv-sm border border-line bg-transparent px-s3 py-[calc(var(--dv-s1)*1.5)] text-sm font-medium text-text-2 hover:border-gold hover:text-gold disabled:opacity-60 disabled:hover:border-line disabled:hover:text-text-2"
      onClick={() => revisionSequence.replay()}
    >
      <span aria-hidden="true">↻</span>
      {/* On phones the button is the glyph alone; the word stays for screen readers. */}
      <span className="max-[30rem]:sr-only"> Replay</span>
    </button>
  );
}
