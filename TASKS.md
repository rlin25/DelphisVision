# Task Manifest (Linear-ready)

Format: one row per issue. `Deps` lists issue IDs that must be done first. `Reads` lists the files the issue is built against. `Done when` is the exit test. Labels: `human` means only the owner can do it. Day numbers match `SCHEDULE.md`.

## Factory rules

1. Contracts are inputs, not suggestions. If code and a contract disagree, the code is wrong, unless the issue is explicitly "change the contract". Contract changes go in their own PR and update the drift test.
2. No module imports another module's internals. Everything crosses a boundary through the adapter protocol, the API, the event envelope, or a Celery task signature.
3. Integration tests use real Postgres and real Redis. Hindsight is faked at the `MemoryLayer` protocol except in the nightly job.
4. One issue per PR, target under 400 changed lines, tests included.
5. Visual work (anything under `web/`) ships with a screenshot in the PR for the owner's review.
6. Anything that spends model tokens in a test must use recorded fixtures unless the issue says otherwise.
7. The day-5 checkpoint is a gate. Nothing under Epics 6 to 9 starts before it passes, except issues marked parallel.

## Epic 0: Owner prerequisites (human, before day 0)

| ID | Title | Deps | Done when |
|---|---|---|---|
| DV-001 | **DONE 2026-11-28.** Contabo VPS, SSH keys, firewall, domain and DNS (see `DEPLOY.md`) | | `ssh` works; domain resolves; ports 80, 443 open |
| DV-002 | Create the Slack workspace, app, one channel; install and capture signing secret and bot token | | `slack-contract.md` setup list complete; test message visible in the channel |
| DV-003 | **DONE 2026-11-28 (Anthropic key, dedicated, with a spend limit).** Pick model providers and keys for the classifier, adversary and Hindsight; set billing alerts | | Keys in the secrets store; a billing alert exists |
| DV-004 | **Repo DONE 2026-11-30 (github.com/rlin25/DelphisVision); uptime monitor due the day before the demo link goes on Upwork.** Create the public GitHub repo and uptime monitor account; set up an alert channel | | Repo exists; monitor can reach a test URL |
| DV-005 | **DONE 2026-11-30** (dates made relative to load; launch prompt reworded). Review and approve `seed/seed.json` wording and the six suggested prompts | | Owner signs off; changes committed |

## Epic 1: Spike and foundations (day 0 to 1)

| ID | Title | Deps | Reads | Done when |
|---|---|---|---|---|
| DV-010 | **MOSTLY DONE 2026-11-28; remaining: S11 outage drill and S10 with real prices.** Run the Hindsight spike (`python3 spike/run_spike.py`, then `--phase s11`), review `spike-results.md`, fix any shape mismatches in the harness | DV-001, DV-003 | SPIKE.md, spike/README.md | Every experiment has a recorded number and the S7 branch is chosen |
| DV-011 | **DONE 2026-11-28 from spike results; real shapes in `spike/out/schemas.json` still to be pasted into the adapter if any `(?)` remain.** Update `hindsight-adapter.md` and `config.yaml` from spike results | DV-010 | SPIKE.md | No `(?)` left, or each left has an owner note |
| DV-012 | Monorepo skeleton: `api/`, `worker/`, `web/`, `contracts/`, `seed/`, `tests/`, docker compose, Makefile | | DECISIONS.md | `make up` starts Postgres, Redis, a stub API and web |
| DV-013 | Migrations from `schema.sql`; seed loader building the seed sandbox from `seed.json` (renders the `{{date_long:+N}}` and `{{date_short:+N}}` date tokens relative to the load date; `SEED_CLOCK` pins it, tests pin 2026-12-02) | DV-012 | schema.sql, seed.json | Loader produces 25 decisions, 32 versions, 8 edges; idempotent |
| DV-014 | Drift tests: OpenAPI, event schema, classifier schema, SQL | DV-012 | contracts/* | CI fails when a response, event or column diverges |
| DV-015 | `MemoryLayer` protocol, real Hindsight implementation, in-memory fake | DV-011, DV-012 | hindsight-adapter.md | Contract test passes against both implementations |
| DV-016 | CI pipeline: lint, unit, scenario suite scaffold, drift | DV-014 | ACCEPTANCE.md | Green on main |

## Epic 2: Ingest, sessions, realtime (day 2)

| ID | Title | Deps | Reads | Done when |
|---|---|---|---|---|
| DV-020 | Config loader with env substitution and validation | DV-012 | config.yaml | Bad config fails startup with a clear message |
| DV-021 | `POST /session`: cookie, per-IP limit, sandbox provisioning (row copy + bank clone), warm pool if enabled | DV-013, DV-015, DV-020 | ghost-state-machine.md §8 | New visitor ready under 6 s p95; second call reuses the sandbox |
| DV-022 | `POST /messages`: origin drop, length cap, rate limit, idempotent insert, enqueue | DV-021 | ghost-state-machine.md §1 | Scenarios S02, S03 and case G28 pass |
| DV-023 | Outbox writer (`next_event_seq`) and publisher to Redis streams with a sweeper | DV-013 | ghost-state-machine.md §3, §7 | Scenario S16 passes |
| DV-024 | `GET /events` over SSE with Last-Event-ID catch-up, heartbeat, `system.resync` | DV-023 | openapi.yaml, events.schema.json | Scenario S11 passes |
| DV-025 | `GET /graph`, `GET /decisions/{id}`, `GET /usage`, `GET /health` | DV-013 | openapi.yaml | Responses validate against the OpenAPI file |
| DV-026 | Load test script and the Contabo baseline run (5 simultaneous visitors) | DV-021, DV-024 | SPIKE.md S9 | Report with p50 and p95 and RAM |

## Epic 3: Classification pipeline (day 3)

| ID | Title | Deps | Reads | Done when |
|---|---|---|---|---|
| DV-030 | Candidate retrieval: recall then resolve in Postgres, filter to active, fallback to all-active | DV-015, DV-013 | hindsight-adapter.md | Recall outage falls back (scenario S12) |
| DV-031 | Classifier call: prompt, schema validation, drop on invalid, ledger row | DV-020 | classifier.schema.json | Scenario S13 passes; injection cases G24, G25 pass |
| DV-032 | Golden harness running `golden-cases.json` with a score report | DV-031 | seed/golden-cases.json | Report matches the pass bar in the file's notes on recorded fixtures |
| DV-033 | `process_message` worker wiring steps a to i | DV-022, DV-030, DV-031 | ghost-state-machine.md §1 | A message produces a message row with label and confidence |
| DV-034 | Seed bank builder: retain every seed version in order, wait for consolidation, mark ready | DV-015, DV-013 | seed.json | `dv-seed` bank clones cleanly (per S7) |

## Epic 4: Graph writes and review (day 4)

| ID | Title | Deps | Reads | Done when |
|---|---|---|---|---|
| DV-040 | Ghost creation, base version capture, competing groups, `max_pending` rule | DV-033, DV-023 | ghost-state-machine.md §2 | Scenarios S01 (first half) and S09 pass |
| DV-041 | Approve transaction: version bump, new, cancel, losers, outbox rows | DV-040 | ghost-state-machine.md §3 | Scenarios S01, S04, S05, S07, S08 pass |
| DV-042 | Reject, expiry sweep, group-shrink events | DV-040 | ghost-state-machine.md §4 to 5 | Scenario S06 passes |
| DV-043 | `POST /reviews/{ghost_id}` with idempotency | DV-041, DV-042 | openapi.yaml | Double submit returns the first result |
| DV-044 | Slack events endpoint: signature, url_verification, filtering, ingest | DV-022, DV-002 | slack-contract.md | Fixtures in `tests/slack/` pass |
| DV-045 | Slack review prompt posting and `chat.update` after approval | DV-040, DV-044 | slack-contract.md | Prompt appears with buttons; carries origin metadata |

## Epic 5: Checkpoint (day 5)

| ID | Title | Deps | Reads | Done when |
|---|---|---|---|---|
| DV-050 | Slack interactivity endpoint (approve, reject) and prompt replacement | DV-043, DV-045 | slack-contract.md | Signed `block_actions` fixture applies a review; double click is one action |
| DV-051 | Minimal sim chat panel and a bare graph view fed by SSE | DV-024, DV-025, DV-043 | openapi.yaml | A typed message becomes a ghost; approve moves a node |
| DV-052 | **CHECKPOINT**: one Slack message and one sim message flow through to a moving graph; owner reviews a recording | DV-050, DV-051 | ACCEPTANCE.md Script B steps 1 to 4 | Owner signs off, or the cut order in `SCHEDULE.md` is invoked |

## Epic 6: Interface (days 6 to 8)

| ID | Title | Deps | Reads | Done when |
|---|---|---|---|---|
| DV-060 | React Flow graph with ELK left-to-right layout by time; version chains and cross edges | DV-052 | schema.sql header | Seed renders cleanly at 1440 and 1024 widths |
| DV-061 | Node styles: active, superseded, withdrawn (struck out), ghost (dashed, faded), competing | DV-060 | ghost-state-machine.md §2 | Visual review with screenshots |
| DV-062 | Zustand store: selection, event application with `version_counter` guard, reconnect and resync | DV-052 | events.schema.json | Out-of-order and duplicate events are ignored |
| DV-063 | Synced panels: timeline, evidence, people, supersession chain from the one store | DV-062 | openapi.yaml | Selecting any node updates all four panels |
| DV-064 | "New version available" badge; jump only when `caused_by_visitor` | DV-062 | DECISIONS.md UI behavior | Matches Script B step 4 |
| DV-065 | Chat panel: suggested prompts, pending items with countdown, approve and reject buttons, system replies | DV-051 | ACCEPTANCE.md Script A | Steps 2 to 7 of Script A |
| DV-066 | Evidence worker: `retain_version`, `watch_evidence`, reconciliation, `evidence.ready` | DV-041, DV-015 | hindsight-adapter.md | Evidence moves gathering → ready; failure → unavailable |
| DV-067 | Provenance panel: chain built from Postgres versions and quotes, Hindsight history shown when present, "gathering" state, reconciliation flag | DV-063, DV-066 | openapi.yaml | Shows quotes with source message references |
| DV-068 | Apply the design system: import `design/tokens.css`, Tailwind config from the variables, restyle all four panels, header and chat to match `design/reference-mock.html` | DV-060, DV-063, DV-065 | design/DESIGN-BRIEF.md, design/tokens.css, design/reference-mock.html | Screenshot at 1440 and 1024 matches the mock; CI check finds no hard-coded colors |
| DV-069 | Revision-sequence animation and Replay button (events replayed from stored data, reduced-motion honored) | DV-061, DV-064, DV-068 | design/DESIGN-BRIEF.md Motion | Sequence runs in about 3.6 s; Replay costs no API calls; reduced motion is instant |
| DV-078 | Make Hindsight visible: store `candidate_source` and `candidate_matches` on each ghost (classifier step); show the "Hindsight matched…" line on the ghost and chat card, "Hindsight's current belief" in the drawer, Hindsight calls and recall latency in the health panel | DV-041, DV-066, DV-068 | design/DESIGN-BRIEF.md (Hindsight stays visible), schema.sql, openapi.yaml | A recall-found ghost shows the match line; a fallback ghost says so; the belief block appears after consolidation |

## Epic 7: Differentiators and guards (days 8 to 10)

| ID | Title | Deps | Reads | Done when |
|---|---|---|---|---|
| DV-070 | Adversary call per ghost, stored, shown on the ghost and in Slack | DV-040 | config.yaml adversary | One call per ghost; 280 character cap enforced |
| DV-071 | Usage ledger, per-session meter, near-cap and at-capacity states, global daily cap | DV-022, DV-031 | config.yaml budget | Scenario S10 and drill C7 pass |
| DV-072 | Rate limits and per-IP session limit | DV-021 | config.yaml | Drill C10 passes |
| DV-073 | Sandbox idle expiry sweep and bank deletion | DV-021 | ghost-state-machine.md §8 | Scenario S15 passes |
| DV-074 | Timeouts, retry button, dead letters, degraded badge | DV-033 | hindsight-adapter.md | Drills C1, C2 pass |
| DV-075 | Health endpoint data, in-app health panel | DV-074, DV-071 | openapi.yaml | Panel shows queue depth, latency, memory layer, meter |
| DV-076 | Synthetic check every 10 minutes in a hidden sandbox; alert; resting state | DV-075 | config.yaml monitoring | Drill C8 passes |
| DV-077 | Usage meter UI with warning and capacity state | DV-071, DV-065 | ACCEPTANCE.md Script A step 8 | Visual review |

## Epic 8: Deploy and tuning (days 11 to 12)

| ID | Title | Deps | Reads | Done when |
|---|---|---|---|---|
| DV-080 | Production compose, Caddy, HTTPS, restart policies, secrets, backups of Postgres | DV-001, DV-026 | DECISIONS.md | Public URL serves over HTTPS; reboot recovers automatically |
| DV-081 | Tune `floor`, `auto_apply`, budget numbers against the golden suite with the real model | DV-032, DV-071 | config.yaml | Golden pass bar met; config values committed with a note |
| DV-082 | Run Script A with someone unfamiliar; run Script B twice; run drills C1 to C12 | DV-080, DV-081 | ACCEPTANCE.md | Findings filed as issues; blockers fixed |
| DV-083 | `make reset-live` for the Slack sandbox | DV-013 | ACCEPTANCE.md Script B | One command restores the seed state |

## Epic 9: Polish and launch (days 12 to 14, buffer included)

| ID | Title | Deps | Reads | Done when |
|---|---|---|---|---|
| DV-090 | Visual polish pass with owner review loops (spacing, motion, empty states, mobile width) | DV-082 | | Owner sign-off |
| DV-091 | README, architecture write-up, roadmap, repo cleanup, license | DV-082 | README.md, DECISIONS.md | A stranger can understand the project from the README |
| DV-092 | Launch: switch uptime monitor to the public URL, final rehearsal, publish repo | DV-090, DV-091 | ACCEPTANCE.md | Script A passes on the public URL |

## Cut order (if behind)

Follows `SCHEDULE.md`: DV-070 (adversary) first, then health-panel detail beyond DV-076, then Cancellation polish in DV-061. Never cut DV-050, DV-052, DV-041, DV-023 or DV-044.
