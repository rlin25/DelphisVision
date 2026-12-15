import type { ReactNode } from "react";

/**
 * The 52-high header from design/reference-mock.html: wordmark, company line, then the right-hand
 * slots. Later issues fill the named slots without touching the layout:
 *  - `status`     (data-slot="header-status"): connection / API status badges. Always text plus a
 *                  shape glyph, never color alone (DESIGN-BRIEF rule 4).
 *  - `usageMeter` (data-slot="usage-meter"): DV-077, the per-session usage meter.
 *  - `health`     (data-slot="health-panel"): DV-075, the health panel toggle.
 *  - `replay`     (data-slot="replay"): DV-069, the Replay button (components/revision). Empty: a disabled stand-in.
 * Empty slots render nothing, so the header reads the same with or without them.
 */
export function AppHeader({
  status,
  usageMeter,
  health,
  replay,
  note = "demo sandbox · resets after 1 h idle",
}: {
  status?: ReactNode;
  usageMeter?: ReactNode;
  health?: ReactNode;
  replay?: ReactNode;
  /** The wide-screen line about the sandbox shown. */
  note?: string;
}) {
  return (
    <header
      className="flex h-[3.25rem] shrink-0 min-w-0 items-center gap-s2 border-b border-line-soft px-s4 desk:gap-s4 desk:px-s5"
      data-testid="app-header"
    >
      <h1 className="m-0 shrink-0 font-display text-lg font-semibold tracking-[0.01em]">
        Delphi&apos;s <span className="text-gold">Vision</span>
      </h1>
      <span className="hidden truncate text-sm text-text-2 desk:inline">Tidewell · six months of decisions</span>
      <span className="flex-1" />
      {status && (
        <span className="flex min-w-0 items-center gap-s3 text-sm text-text-2" data-slot="header-status">
          {status}
        </span>
      )}
      {usageMeter && (
        <span className="flex items-center" data-slot="usage-meter">
          {usageMeter}
        </span>
      )}
      {health && (
        <span className="flex items-center" data-slot="health-panel">
          {health}
        </span>
      )}
      <span className="hidden text-sm text-text-2 min-[75rem]:inline">{note}</span>
      <span className="flex items-center" data-slot="replay">
        {replay ?? <ReplayPlaceholder />}
      </span>
    </header>
  );
}

/** The mock's Replay button, disabled: shown when no replay control is passed in. */
function ReplayPlaceholder() {
  return (
    <button
      type="button"
      disabled
      title="Replay arrives with the revision sequence"
      className="rounded-dv-sm border border-line bg-transparent px-s3 py-[calc(var(--dv-s1)*1.5)] text-sm font-medium text-text-2 disabled:opacity-60"
    >
      <span aria-hidden="true">↻</span>
      <span className="max-[30rem]:sr-only"> Replay</span>
    </button>
  );
}

/** A status line for the header-status slot: a glyph (shape cue) plus text, colored by state. */
export function StatusBadge({ ok, label, name }: { ok: boolean; label: string; name: string }) {
  return (
    <span className="inline-flex items-center gap-s1 whitespace-nowrap" data-state={ok ? "ok" : "down"} title={`${name}: ${label}`}>
      {/* Phones keep the glyph and state; the name returns from 30rem (480) up. */}
      <span className="max-[30rem]:sr-only">{name}: </span>
      <span className={ok ? "text-active" : "text-withdrawn"}>
        <span aria-hidden="true">{ok ? "● " : "▲ "}</span>
        {label}
      </span>
    </span>
  );
}
