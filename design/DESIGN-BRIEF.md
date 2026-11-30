# Design brief

Settled with the owner. The factory treats this as fixed input, like `DECISIONS.md`. Visual target: `design/reference-mock.html` (open it in a browser, press Replay). Values: `design/tokens.css`.

## Intent
A serious decision-tracking tool made by someone with taste, not a template dashboard. It must hold up in a screen recording and in a single screenshot on a portfolio page.

## Rules
1. **Dark, cool slate.** Evidence text sits on the lighter `--dv-surface-2` so long reading stays comfortable.
2. **Gold is reserved.** `--dv-gold` appears only on ghosts, the pending approval card, the "proposed" provenance link, the "now" timeline dot and the confidence bar. Never for buttons elsewhere, links or decoration. That is what makes the eye land on the revision.
3. **Restrained Delphi theming.** One serif (Fraunces) for the wordmark, decision titles and quotes. Instrument Sans for everything else. Tabular figures for versions, dates and confidence. No columns, laurels or clip art.
4. **Status never relies on color alone:**

| State | Shape cue | Color |
|---|---|---|
| active | solid outline, confidence bar | `--dv-active` |
| superseded | faded text, thin outline, "replaced by" note, dotted edge | `--dv-superseded` |
| withdrawn | struck-through title, "withdrawn" label | `--dv-withdrawn` |
| ghost (pending) | **dashed** outline, translucent fill, slow breathing pulse | `--dv-gold` |
| competing ghosts | two dashed ghosts on one chain, each with its own approve control; the rest dim | `--dv-gold` |
| rejected | ghost shakes once (150 ms) and fades | `--dv-rejected` |
| expired | ghost dissolves, short "expired" note in chat | `--dv-expired` |
| selected | white 2 px outline | `--dv-text` |

5. **Node card content:** title, version badge, one short date or note line, confidence bar on the active version. Team appears as a lane label and a chip in the drawer. Details live in the drawer, never on the canvas.
6. **Provenance chain** is a vertical list, newest at top. Every link shows version, date, quote (serif italic), speaker, channel, and what it changed from. Nothing is hidden behind a click. A gathering state shows a skeleton link with "gathering evidence".

## Hindsight stays visible
Hindsight must read as a working component, not a logo.
1. **Ghost "why this one" line:** shows how the target was found, for example "Hindsight matched D-004 · 3 versions". When recall timed out and all active decisions were used, it says "Matched from all active decisions". The text comes from `candidate_source` and `candidate_matches` on the ghost.
2. **Drawer, "Hindsight's current belief":** below the Postgres provenance chain, the consolidated observation text with a small Hindsight label. Shown only when it exists; in cloned visitor banks it may be empty until the first revision, with a "gathering" state while consolidation runs.
3. **Health panel:** Hindsight calls, tokens and recall latency, next to the usage meter.
Use neutral styling for these labels. Gold stays reserved for ghosts and the revision moment.

## Layout (desktop, 1440 and 1024 widths)
- Header 52 px: wordmark, company line, sandbox note, **Replay** button.
- Left column 300 px: simulated team chat, pending proposal card, suggested-prompt chips, input.
- Center: the graph fills the remaining space. Lanes by team, left to right by time (ELK).
- Right drawer 340 px: selected decision, tags, confidence, provenance chain.
- Bottom strip 92 px: timeline of the selected decision's versions, with "now".
- Below 900 px: read-only graph with a bottom sheet for the drawer; chat opens as a full-screen layer. The full interaction is a desktop experience and the README says so.

## Motion: the revision sequence (about 3.6 s)
| Step | Time | What happens |
|---|---|---|
| 1 | 0 | Ghost node and edge fade in (500 ms), chat shows the pending card |
| 2 | on approval | Ghost solidifies (400 ms); gold fades to the active color |
| 3 | +400 ms | New version node settles in, chain edge re-routes (700 to 800 ms) |
| 4 | +600 ms | Drawer, timeline and chat flash a gold inset (900 ms) |
| 5 | | Selection stays put, except the jump when `caused_by_visitor` (DECISIONS.md) |

- A new event arriving mid-sequence cuts the sequence short and applies the final state.
- **Replay button** re-runs the last revision from stored events, with no new chat and no cost.
- `prefers-reduced-motion`: all durations zero (already in `tokens.css`), states change instantly.

## Implementation rules
- Use only the variables in `tokens.css`; no raw hex or px in components. A lint rule or grep check in CI fails on hard-coded colors.
- Color contrast: body text at least 4.5:1, `--dv-text-3` never used for anything a visitor must read.
- Fonts load from Google Fonts with `font-display: swap`; fall back to Georgia and system-ui.
- Screenshot tests at 1440 and 1024 for: seed idle, ghost pending, two competing ghosts, after approval, withdrawn node, gathering evidence state.
