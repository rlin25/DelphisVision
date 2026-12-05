# Delphi's Vision: Decision Log (mini version)

Every call below is settled. The build factory should treat this as fixed input.

## Revision 2 (what changed, and where the detail lives)

- Hindsight's real API was checked. A `clone` endpoint and an observation history endpoint exist; speed, cost and recall quality are still measured by the Day-0 spike (`SPIKE.md`). Corrected adapter: `contracts/hindsight-adapter.md`.
- **Graph model:** a decision is a lineage; each revision adds a version node; the graph draws one node per version. Cross-decision edges (supersedes, relates) come from the seed. See `contracts/schema.sql`.
- **Sandbox reviews everything:** `classifier.review_all: true`. Auto-apply above a confidence threshold exists as a config flag but is off. Reason: the ghost-then-approve moment must show every time in the demo.
- **Candidate retrieval** uses Hindsight recall first and falls back to passing every active decision to the classifier, so a recall miss or outage never stops a message.
- **Outbox:** events are written to Postgres in the same transaction as the change and published to Redis afterward, so a crash between the two cannot lose an event.
- **Classifier output** now also carries a normalized `statement`, a `title` and a `team` (new decisions), so a ghost can display what it proposes.
- **Message cap** is 500 characters.
- **Slack feeds one fixed owner sandbox** shown at an unlisted `/live` route. Public visitors use only the simulated chat.
- New files: `schema.sql`, `ghost-state-machine.md`, `config.yaml`, `slack-contract.md`, `seed/seed.json`, `seed/golden-cases.json`, `ACCEPTANCE.md`, `TASKS.md`, `SPIKE.md`.

## Purpose
Two-week Upwork showpiece. One moment must work: a message revises a past decision and the graph updates live.

## Pipeline
1. Message arrives from the real Slack adapter or the simulated chat. Both use the same ingest API.
2. Length cap, origin/transaction stamping, idempotency check.
3. Hindsight recall returns the top 3 candidate decisions, resolved against Postgres and filtered to active ones. If recall fails or resolves nothing, every active decision (at most 40) is used instead.
4. One classifier call returns a closed-set result: label, target (or none), confidence, plus statement, title and team where relevant.
5. Not a decision, or below the confidence floor: dropped with a short chat reply. Otherwise a ghost node is proposed.
6. In the sandbox every proposal waits for a human (`review_all`). A human approves or rejects in Slack buttons or the sim chat.
7. On approval, one Postgres transaction updates the graph and writes the events (outbox); a publisher then appends them to the visitor's Redis stream. The same approval is retained into Hindsight afterward. Nothing is retained into Hindsight before approval.
8. Evidence quotes and belief history fill into the provenance panel when consolidation finishes, and a reconciliation check flags any disagreement with Postgres.

## Rules
- **Labels:** new_decision, revision, cancellation, not_decision.
- **Cancellation:** node stays, marked withdrawn, history kept.
- **Uncertain match:** goes to review. Nothing changes in the graph until approved.
- **Pending state:** ghost node (dashed, faded, linked to suspected target).
- **Competing revisions on one decision:** both show as ghosts, a human picks, loser fades but stays in history.
- **Unreviewed ghosts:** expire after about 10 minutes, recorded as "expired, never reviewed", countdown shown on the pending item.
- **Confidence:** model judgment from one combined call, not a calibrated probability. A floor and an auto-apply threshold live in `config.yaml`, tuned against `seed/golden-cases.json`. Calibration is roadmap.
- **Graph model:** a decision is a lineage with a monotonic `current_version`; the graph draws one node per version, chained left to right by time. A ghost is a proposed next version. Only active decisions can be targeted.
- **Write rules:** all lock ordering, idempotency and race handling are in `contracts/ghost-state-machine.md`.
- **Version counter:** monotonic per decision. Stale or duplicate writes are rejected.
- **Loop prevention:** every write carries origin and transaction_id. Ingest drops anything stamped as ours and is idempotent on transaction_id.
- **Source of truth for the graph:** Postgres. Hindsight fills evidence behind it. A reconciliation check flags mismatches.
- **Adversary agent:** one extra model call per ghost node (not per message). Posts a short challenge shown on the ghost. Oracle is seeded and static.

## Sandbox
- Free-form box is the default and only mode. There is no scripted replay mode; the header's Replay button (see Design) re-animates the last revision from stored data, with no new chat and no model call.
- Simulated chat is the public front door. Real Slack adapter exists too (one channel, Events API plus interactivity endpoint).
- Visitor identity: anonymous cookie session. Per-IP limit on new sessions. Global daily cost cap is the final safety net.
- Each visitor gets a copy of one fully consolidated seed bank (zero model calls at start) through Hindsight's `clone` endpoint. Fallbacks, in order, if the spike shows clone is slow or lossy: a warm pool of pre-cloned banks, then transfer export and import, then a shared read-only seed with visitor changes kept in Postgres only (see `SPIKE.md`).
- Bank expires one hour after last activity.
- Visible usage meter with a warning near the cap. Friendly "demo is at capacity" and "demo is resting" states.
- Abuse containment: message length cap, closed-set classifier output, visitor text treated strictly as data, anything off-schema dropped.
- Failures: short timeout plus one retry, then "couldn't process, try again" with a retry button. Failed attempts do not count against the meter. Failures go to the dead letter queue. Status badge shows when the memory layer is slow.

## Seed
Fictional software startup. About 25 decisions across product, engineering, marketing and finance over six months. Chains: a launch date moved twice, a vendor swap, a pricing change later withdrawn. A few deliberately ambiguous decisions. Suggested prompts written to hit the chains. Seed is swappable.

## Stack (built)
Postgres (graph, review queue), Hindsight (memory layer, fresh bank on latest version), Redis (streams, Celery broker), FastAPI, Celery with dead letter queue, SSE to the browser, Next.js, Tailwind, shadcn/ui, React Flow with ELK layout, Zustand for shared selection state, one small chart library, Caddy for HTTPS.
Hosting: single Contabo VPS (6 vCPU, 12 GB RAM), one Docker Compose stack. Live at `richardslin.com/delphisvision` (path, not subdomain); see `DEPLOY.md`. The factory runs off this box so agent builds never compete with the load test.

## UI behavior
- One Zustand store drives timeline, evidence, people and supersession panels.
- Selected decision stays put when a new version arrives. A "new version available" badge animates. Exception: the view jumps automatically when the visitor's own approval caused the change.
- Provenance chain panel shows evidence quotes and belief history, with a "gathering evidence" state until consolidation finishes.
- In-app health panel: queue depth, latency, usage meter.

## Observability
Structured logs plus health panel. External uptime monitor plus a synthetic end-to-end message every 10 minutes in a hidden test sandbox. On failure: alert and the page switches to "demo is resting". Container restart policy handles simple crashes.

## Repo
Public, with README, architecture write-up, contracts, drift tests and roadmap.

## Roadmap (README only, not built)
JWT-bound session contexts. Tiered processing and circuit breakers. Hierarchical clustering and viewport culling. WebGL macro view. Cursor-based backfill sharding. RLS with partitioned tables, tenant-isolated vector tables. Retention and TTL policies. Enterprise ontology dictionary. Confidence calibration. Dual vector columns for model upgrades. Postgres LISTEN/NOTIFY invalidation signals. Audited break-glass provenance overrides. Parent-child linking and sliding windows. Granular task manifests and microchunking. Jira integration. Prometheus, Grafana and OpenTelemetry. Aging alerts to Slack. Oracle agent with real history.

## Design language (settled)
Dark cool slate; gold accent reserved for ghosts and the revision moment; Fraunces for display and quotes, Instrument Sans for the rest; ghost is dashed, translucent and slowly pulsing; graph-dominant layout with chat left, drawer right, timeline below; a choreographed 3.6 s revision sequence with a Replay button and reduced-motion support; status always has a shape cue as well as a color. Detail in `design/DESIGN-BRIEF.md`, values in `design/tokens.css`, target in `design/reference-mock.html`.

## Spike outcome (Day 0, run 20261129-005742, Hindsight latest with claude-haiku-5-5)
- **Per-visitor banks: go, with a warm pool.** Clone works (async, about 2 s alone, about 7 s with 5 at once), recall on the clone matches the source, isolation holds. Clone does not carry observation history and costs about 2 LLM calls.
- **Provenance panel builds from Postgres versions and quotes.** Hindsight's observation history is shown when present (the owner's `/live` bank and any revision made inside a visitor bank), not relied on.
- **Candidate retrieval stays recall-first** (13 of 13 on the test messages) with a 2 s timeout and the all-active fallback, because recall slows to about 5 s when several visitors are active.
- **Capacity:** at most 6 active visitor sandboxes and a 3-bank warm pool. CPU, not RAM, is the limit.
- **Costs:** about 3.4 LLM calls per retained version (about 2,650 in and 335 out tokens), same in verbatim and concise mode, so `verbatim` stays. Consolidation takes 0.6 to 6.5 s; no explicit trigger needed.
- **Decision IDs** round-trip through `metadata` (fallback: parse the `[D-nnn vN]` prefix).
- Still to measure: outage behavior (S11) and dollar cost with real prices (S10).

## Seed dates (settled 2026-11-30)
The three D-004 launch dates are tokens (`{{date_long:+N}}`, `{{date_short:+N}}`) rendered N days after the load date, so the launch is always upcoming however long the demo stays live. `SEED_CLOCK` pins the load date; tests, goldens and the spike pin `2026-12-02`, which renders January 20, February 10 and February 24. The first suggested prompt is "Actually, let's push the launch back a month". The seed was approved by the owner on 2026-11-30.

## Open items
Resolved by reading the API: a clone endpoint (`POST .../clone`) and an observation history endpoint (`GET .../memories/{id}/history`) exist.

Still to be measured on Day 0 (`SPIKE.md`): clone speed and zero-LLM behavior; retain and consolidation cost per approved change; whether a decision ID survives the recall round trip; recall quality on the 13 revision cases; consolidation latency; which retain extraction mode to use.

Also open: Contabo load test with a handful of simultaneous visitors (day two); budget numbers in `config.yaml` are placeholders until spike S10.
