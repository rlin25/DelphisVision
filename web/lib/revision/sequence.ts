// The revision sequence (design/DESIGN-BRIEF.md "Motion", about 3.6 s) as a pure timeline.
//
// | Step | Phase     | Starts                          | Lasts                         |
// |------|-----------|---------------------------------|-------------------------------|
// | 1    | `ghost`   | 0                               | --dv-t-ghost-in, then a hold  |
// | 2    | `approve` | ghost-in + GHOST_HOLD_MS        | --dv-t-approve                |
// | 3    | `settle`  | +approve (the brief's "+400")   | max(--dv-t-split, -reroute)   |
// |      | `settled` | settle end                      | FLASH_GAP_MS (the brief's "+600") |
// | 4    | `flash`   | settled + FLASH_GAP_MS          | --dv-t-panel-flash            |
//
// With the tokens' values that is 0, 900, 1300, 2100, 2700 and done at 3600 ms. A live approval
// starts at `approve` (the ghost was already on screen); Replay starts at `ghost`. Under
// prefers-reduced-motion there are no steps at all: the final state shows at once.

export type SequencePhase = "ghost" | "approve" | "settle" | "settled" | "flash";

export interface Durations {
  ghostIn: number;
  approve: number;
  split: number;
  reroute: number;
  flash: number;
}

/** The values in design/tokens.css, used when the tokens cannot be read (tests, SSR). */
export const TOKEN_DURATIONS: Durations = { ghostIn: 500, approve: 400, split: 700, reroute: 800, flash: 900 };

/** How long the ghost shows as pending before the approval lands (mock: ghost-in + 400 ms). */
export const GHOST_HOLD_MS = 400;
/** Step 4 starts 600 ms after the new version has settled. */
export const FLASH_GAP_MS = 600;

export interface SequenceStep {
  phase: SequencePhase;
  /** ms from the start of the run. */
  at: number;
}

export interface SequencePlan {
  steps: SequenceStep[];
  /** ms from the start until the sequence is over and the plain final state shows. */
  total: number;
}

/** The steps of one run. `reducedMotion` (or all-zero durations) gives no steps and total 0. */
export function planSequence(
  d: Durations,
  from: "ghost" | "approve" = "ghost",
  reducedMotion = false,
): SequencePlan {
  const zero = Object.values(d).every((v) => v <= 0);
  if (reducedMotion || zero) return { steps: [], total: 0 };
  const approve = d.ghostIn + GHOST_HOLD_MS;
  const settle = approve + d.approve;
  const settled = settle + Math.max(d.split, d.reroute);
  const flash = settled + FLASH_GAP_MS;
  const all: SequenceStep[] = [
    { phase: "ghost", at: 0 },
    { phase: "approve", at: approve },
    { phase: "settle", at: settle },
    { phase: "settled", at: settled },
    { phase: "flash", at: flash },
  ];
  const offset = from === "approve" ? approve : 0;
  return {
    steps: all.filter((s) => s.at >= offset).map((s) => ({ ...s, at: s.at - offset })),
    total: flash + d.flash - offset,
  };
}

function cssMs(style: CSSStyleDeclaration, name: string): number | null {
  const raw = style.getPropertyValue(name).trim();
  if (!raw) return null;
  const n = parseFloat(raw);
  if (!Number.isFinite(n)) return null;
  return raw.endsWith("ms") ? n : raw.endsWith("s") ? n * 1000 : n;
}

/** The motion tokens as the page has them (zero under reduced motion), falling back per token. */
export function readDurations(): Durations {
  if (typeof window === "undefined" || typeof getComputedStyle !== "function") return { ...TOKEN_DURATIONS };
  const style = getComputedStyle(document.documentElement);
  const pick = (name: string, fallback: number) => cssMs(style, name) ?? fallback;
  return {
    ghostIn: pick("--dv-t-ghost-in", TOKEN_DURATIONS.ghostIn),
    approve: pick("--dv-t-approve", TOKEN_DURATIONS.approve),
    split: pick("--dv-t-split", TOKEN_DURATIONS.split),
    reroute: pick("--dv-t-reroute", TOKEN_DURATIONS.reroute),
    flash: pick("--dv-t-panel-flash", TOKEN_DURATIONS.flash),
  };
}

/** True when the visitor asked for reduced motion. */
export function prefersReducedMotion(): boolean {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") return false;
  return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}
