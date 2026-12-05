# Build log

This log collects the decisions made during the build, as recorded in each merged PR. Entries are grouped by issue (see `TASKS.md`) in issue order, and each one links its PR. PRs whose descriptions had no decisions section show their notable choices instead, or just what they delivered. Settled product decisions live in `DECISIONS.md`; this file covers implementation choices made along the way.

This covers PRs #1 to #68. DV-067 (provenance panel) and DV-078 (Hindsight match line) were still open when it was compiled. Add their entries when they land.

## Epic 1: spike and foundations

**DV-012 Monorepo skeleton** ([#1](https://github.com/rlin25/DelphisVision/pull/1))
- `httpx2` replaces `httpx` in the test dependencies (owner approved). `/healthz` is a liveness stub, separate from the contract's `/v1/health`. Caddy must use `handle`, not `handle_path`. Postgres and Redis are not published, and the API and web bind to 127.0.0.1 only.

**DV-013 Migrations and seed loader** ([#4](https://github.com/rlin25/DelphisVision/pull/4), [#17](https://github.com/rlin25/DelphisVision/pull/17))
- `psycopg[binary]==3.2.13` was taken as part of the settled Postgres stack. `schema_migrations` is bookkeeping outside the contract, and the SQL drift test ignores it. `tools/dispatch.py` is excluded from ruff instead of being reformatted.
- Review fix: a null `source_message_id` is omitted from seed evidence quotes.

**DV-014 Drift tests** ([#8](https://github.com/rlin25/DelphisVision/pull/8), [#19](https://github.com/rlin25/DelphisVision/pull/19))
- Drift tests compare OpenAPI, the event schema, the classifier schema and SQL with the code. A review fix added date-time format, column precision and live-event checks.

**DV-015 MemoryLayer protocol, Hindsight adapter, fake** ([#7](https://github.com/rlin25/DelphisVision/pull/7), [#12](https://github.com/rlin25/DelphisVision/pull/12), [#18](https://github.com/rlin25/DelphisVision/pull/18), [#24](https://github.com/rlin25/DelphisVision/pull/24))
- One contract suite runs against the fake, the real adapter on an HTTP stub, and a live server (nightly only). Contract change: `RetainHandle` carries `decision_id` and `version`, and `memory_id` is always `None` on real Hindsight.
- Review fixes: evidence is never reported `ready` too early, broken HTTP replies are wrapped, and error responses are closed even when the body read fails.

**DV-016 CI pipeline** ([#30](https://github.com/rlin25/DelphisVision/pull/30))
- Scenario ids, names and steps are read from `seed/golden-cases.json` `scenario_cases`, with one module per scenario so parallel agents do not conflict. S14 was assigned to DV-041 because it needs an approve.
- CI service ports are mapped to the runner host (runners are isolated). PR runs cancel superseded runs; pushes to main never do.

**DV-100 Fake evidence parity** ([#28](https://github.com/rlin25/DelphisVision/pull/28))
- The fake's `evidence_for` now handles versions the same way as the real adapter.

## Epic 2: ingest, sessions, realtime

**DV-020 Config loader** ([#5](https://github.com/rlin25/DelphisVision/pull/5), [#22](https://github.com/rlin25/DelphisVision/pull/22))
- PyYAML was adopted per issue #3. A bad config prints every bad key and the process exits non-zero. Review fix: pasted secrets are never accepted or logged, and infinite values are rejected.


**DV-021 POST /session, sandboxes, warm pool** ([#26](https://github.com/rlin25/DelphisVision/pull/26))
- A random IP-hash salt is created on first use and kept in Redis, apart from Postgres. Only the last `X-Forwarded-For` entry from a private peer is trusted, and an IPv6 /64 counts as one visitor.
- Resuming a session does not extend the sandbox. Warm sandboxes are `ready` sandboxes with no session, and expire after 24 h if unclaimed.

**DV-022 POST /messages** ([#34](https://github.com/rlin25/DelphisVision/pull/34), contract [#29](https://github.com/rlin25/DelphisVision/pull/29))
- Checks run in this order: origin, length, session, rate limit, budget, insert. The length cap is checked in code, so the answer is 413 rather than 422. No active session gets 404 `not_found`.
- If Redis is down, rate limiting lets messages through (the budget still caps spend). An enqueue failure still answers 202, and the stale sweep recovers the message.

**DV-023 Outbox and publisher** ([#9](https://github.com/rlin25/DelphisVision/pull/9), [#14](https://github.com/rlin25/DelphisVision/pull/14))
- Stream entries use the explicit Redis ID `{seq}-0`, so a re-publish after a crash is refused by Redis and each event lands exactly once. Review fix: a publish inside an open transaction is refused, and Redis waits are bounded.

**DV-024 GET /events over SSE** ([#10](https://github.com/rlin25/DelphisVision/pull/10), [#16](https://github.com/rlin25/DelphisVision/pull/16), contract [#20](https://github.com/rlin25/DelphisVision/pull/20))
- `system.resync` is per connection and is not written to the outbox. A missing session gets 404. Review fix: the SSE resume races and the idle-reconnect gap are closed.

**DV-025 GET /graph, /decisions, /usage, /health** ([#36](https://github.com/rlin25/DelphisVision/pull/36))
- Optional non-nullable fields are left unset (`response_model_exclude_unset`). An unknown decision gets 404, not 422. Reads do not extend the sandbox's life.
- Usage counts only `counted` ledger rows. `sessions.spent_usd` is no longer read. Health is global, not per sandbox.

**DV-026 Load test** ([#33](https://github.com/rlin25/DelphisVision/pull/33))
- The script uses the standard library only, so it runs with plain `python3`. Event latency is measured from the POST to the next frame on that visitor's stream, an upper bound. `--forwarded-for` gives each visitor its own address. Percentiles are nearest-rank.

## Epic 3: classification pipeline

**DV-030 Candidate retrieval** ([#15](https://github.com/rlin25/DelphisVision/pull/15), [#23](https://github.com/rlin25/DelphisVision/pull/23))
- Recall proposes candidates and Postgres resolves them. If recall fails, every active decision is used. Review fix: settings come from the config loader, and the code refuses to run inside an open transaction.

**DV-031 Classifier call** ([#32](https://github.com/rlin25/DelphisVision/pull/32), contract [#25](https://github.com/rlin25/DelphisVision/pull/25))
- `anthropic==2.14.0` (issue #21). Thinking is off, the key comes from the environment only, and token prices per model are in `config.yaml`. The schema is copied into the package, and a test keeps it identical to the contract.
- No structured outputs: the full schema is validated client side. One Markdown fence around the reply is tolerated. A dropped answer has confidence 0.0.

**DV-032 Golden harness** ([#40](https://github.com/rlin25/DelphisVision/pull/40))
- Candidates are the all-active fallback built from `seed.json`, so the harness needs no database or Hindsight. The label is scored after the floor. Injection leaks are judged on what could reach the visitor.

**DV-033 process_message worker** ([#41](https://github.com/rlin25/DelphisVision/pull/41))
- `celery[redis]==5.7.0`. The worker is the `dv_api.worker` subpackage, run from the API image. The dead letter queue is the `dead_letters` table, and each dead letter emits `message.failed`.
- A `ModelCallError` is final (the SDK already retried). Any other exception gets one pipeline retry. The drop reason is stored in `messages.error`.

**DV-034 Seed bank builder** ([#31](https://github.com/rlin25/DelphisVision/pull/31))
- The seed sandbox `state` is the readiness gate, and the build fingerprint is kept in Redis (no schema change). Each retain waits for its own consolidation, so history stays in order.
- On the server, rebuild with `dv_api.seed_bank`, not a bare seed reload, so the bank dates match the graph.

## Epic 4: graph writes and review

**DV-040 Ghost creation and competing groups** ([#48](https://github.com/rlin25/DelphisVision/pull/48))
- A proposal takes only the sandbox row lock, never the decision row, which keeps approve's lock order. `ghost.competing` is re-emitted for the whole group whenever a ghost joins. A cancellation with no statement falls back to "Withdrawn: <title>."

**DV-041 Approve transaction** ([#55](https://github.com/rlin25/DelphisVision/pull/55))
- Ghosts are locked `FOR NO KEY UPDATE`, because `FOR UPDATE` deadlocks against the `review_actions` foreign-key lock. Losers are locked with `SKIP LOCKED`, and a skipped competitor later resolves as `lost_to_competing`.
- `decision.created` also carries `ghost_id` and `text`. A new decision's owner is the author when the author is a seed person.

**DV-042 Reject, expiry sweep, group shrink** ([#54](https://github.com/rlin25/DelphisVision/pull/54))
- A review that finds an overdue ghost expires it on the spot. The sweep uses one `transaction_id` per sandbox per run and handles one sandbox per transaction.

**DV-043 POST /reviews** ([#59](https://github.com/rlin25/DelphisVision/pull/59))
- Without `actor_id`, the actor is `visitor:{session_id}`. A repeat of any earlier review returns the first result. Only `origin=external` sets `caused_by_visitor`.

**DV-044 Slack events endpoint** ([#37](https://github.com/rlin25/DelphisVision/pull/37))
- The owner sandbox is the `kind = 'slack'` sandbox with bank `dv-slack-live`. `DELPHI_NAMESPACE = uuid5(NAMESPACE_URL, "https://richardslin.com/delphisvision")`. The app's bot ID comes from `authorizations[]`, so there is no `auth.test` call.
- Over-length Slack text is dropped with a 200. The owner sandbox has no session, so session rate limits and budget do not apply to it.


**DV-045 Slack review prompts** ([#53](https://github.com/rlin25/DelphisVision/pull/53))
- Prompts are rendered from ghost state by a reconciler: an immediate sync task plus a 5 s sweep. The last-render digest is kept in Redis. Plain `urllib`, no `slack_sdk`. Rendering never reads the clock, which avoids needless `chat.update` calls.


## Epic 5: checkpoint

**DV-050 Slack interactivity** ([#66](https://github.com/rlin25/DelphisVision/pull/66))
- The prompt is replaced with `chat.update` through the same sync path, not `response_url`. A duplicate click queues no sync. Clicks from other channels are ignored.

**DV-051 Sim loop end to end** ([#65](https://github.com/rlin25/DelphisVision/pull/65))
- An end-to-end test on uvicorn and SSE with the worker on golden fixtures. It uses no Celery broker, and the cookie is sent by hand.

## Epic 6: interface

**DV-060 React Flow graph with ELK** ([#39](https://github.com/rlin25/DelphisVision/pull/39))
- `@xyflow/react@12.12.1`, `elkjs@0.13.0`, `openapi-typescript@7.13.0`. Columns are 30-day buckets, with lanes packed after ELK. Cross-decision edges join current versions and do not affect the layout. `check:api` was added to CI.

**DV-061 Node styles** ([#44](https://github.com/rlin25/DelphisVision/pull/44))
- Ghosts sit in a "Proposed now" column. Competing ghosts fork vertically, ordered by confidence. Competition is recomputed in the client.

**DV-062 Zustand store** ([#45](https://github.com/rlin25/DelphisVision/pull/45))
- `zustand@5.0.16` and `vitest@5.0.5`, with `vite` overridden to 7.3.8. The guards are `version_counter` globally and `payload.version` per decision. A gap triggers a refetch. The last 50 events are kept for Replay.

**DV-063 Synced panels** ([#46](https://github.com/rlin25/DelphisVision/pull/46))
- Testing Library and jsdom were added as dev dependencies. People and evidence come from `/decisions/{id}`; the timeline and supersession chain come from the store. Gold is used only on the timeline "now" dot.

**DV-064 "New version available" badge** ([#47](https://github.com/rlin25/DelphisVision/pull/47))
- The view follows when nothing is selected, and the selection moves only on `caused_by_visitor`. The badge uses a neutral color.

**DV-065 Chat panel** ([#49](https://github.com/rlin25/DelphisVision/pull/49))
- A "not a decision" result is found by re-posting the same `transaction_id`, which costs no new model call. A `message.dropped` event would be cleaner (see the roadmap). Every reply has a glyph and a border style as well as a color.

**DV-066 Evidence worker** ([#67](https://github.com/rlin25/DelphisVision/pull/67))
- Hindsight returns no memory ID, so the `[D-xxx vN]` marker is stored instead. Each poll is a separate task with a countdown. A v1 observation with empty history counts as reconciled. `unavailable` emits no event.

**DV-068 Design system** ([#58](https://github.com/rlin25/DelphisVision/pull/58))
- Tailwind 4.3.5 (CSS-first). No shadcn/ui yet, because the primitives are small. Existing CSS modules were kept. Below 900 px the timeline strip is hidden. The Google Fonts `@import` in `tokens.css` is redundant (a `design/` change for the owner).

**DV-069 Revision animation and Replay** ([#61](https://github.com/rlin25/DelphisVision/pull/61))
- Replay animates the version already in the store and never rewinds it. The sequence takes exactly 3.6 s. With no revision this session, Replay uses the newest seed revision (D-021 v2). "No replay button" in `DECISIONS.md` was read as "no scripted replay mode".
- Owner follow-up (2026-12-05): with no revision this session, Replay now pins D-004, the launch-date story; a session revision in the snapshot still wins. `DECISIONS.md` Sandbox now says there is no scripted replay mode, matching Design's Replay button.

## Epic 7: differentiators and guards

**DV-070 Adversary** ([#52](https://github.com/rlin25/DelphisVision/pull/52))
- An advisory lock plus the ledger row ensure one call per ghost, ever. There is no call at the global cap or for a resolved ghost. The text is cleaned and cut to 280 characters at a word boundary.

**DV-071 Usage ledger and caps** ([#43](https://github.com/rlin25/DelphisVision/pull/43))
- The Hindsight retain estimate is priced at the classifier model. At the global cap, sessions still open (viewing keeps working) and only new messages are refused. Slack rows count toward the daily cap only.

**DV-072 Rate limits and per-IP session limit** ([#38](https://github.com/rlin25/DelphisVision/pull/38))
- `Retry-After` is sent only when the wait is known. A message retry counts against the message limits. The per-address limit stays in Postgres.

**DV-073 Sandbox idle expiry** ([#35](https://github.com/rlin25/DelphisVision/pull/35))
- Expires idle sandboxes, then deletes their rows, streams and banks.

**DV-074 Timeouts, retry, dead letters** ([#50](https://github.com/rlin25/DelphisVision/pull/50))
- A retry of a queued or processing message answers 202. A retry resolves the message's dead letters. The time limits come from the config's timeouts.

**DV-075 Health panel** ([#57](https://github.com/rlin25/DelphisVision/pull/57))
- Hindsight metrics live in Redis. `model_provider` looks at a 15 minute or 10 call window. "Slow" is grey and "down" uses the withdrawn color; gold is not used.

**DV-076 Synthetic check and resting state** ([#63](https://github.com/rlin25/DelphisVision/pull/63))
- The check runs the real pipeline at about $0.45 a month, and its cost is not counted in the budget. Its state is kept in Redis. Alerts go to `DV_ALERT_WEBHOOK_URL` (env only). New sessions are gated while resting, not `POST /messages`.

**DV-077 Usage meter UI** ([#62](https://github.com/rlin25/DelphisVision/pull/62))
- A 429 with `retry_after` means the global cap; one without means the session cap. Near cap shows striped and ▲, and at capacity shows ■.

## Epic 8: deploy and tuning

**DV-080 Production compose, Caddy, backups** ([#51](https://github.com/rlin25/DelphisVision/pull/51))
- `compose.prod.yaml` is an override file (needs Compose 2.24 or newer). Hindsight runs externally by default, with an opt-in in-stack profile. Each service has a memory limit, and Redis runs with `noeviction`. Backups go to `./backups`. `ACME_EMAIL` is required.

**DV-083 make reset-live** ([#42](https://github.com/rlin25/DelphisVision/pull/42))
- `event_counter` is not reset, so viewers resync cleanly. The ledger rows are kept. The reset needs the seed and `dv-seed` to exist already.

## Owner-only items

These need the owner: credentials, a live server, a sign-off, or a choice nobody else should make.

- ~~**Choose a license**~~ Done 2026-12-05: MIT (`LICENSE`), noted in the README.
- **Production deploy (DV-080):** follow `deploy/RUNBOOK.md` steps 0 to 12. Set `ACME_EMAIL`. Pin `HINDSIGHT_IMAGE` if Hindsight runs in the stack. Run `make prod-reset-live` after the deploy and before Script B (DV-083).
- **Slack app (DV-002, DV-044, DV-045, DV-050):** set `SLACK_SIGNING_SECRET`, `SLACK_BOT_TOKEN` and `SLACK_CHANNEL_ID`. Set the Events URL to `https://richardslin.com/delphisvision/api/v1/slack/events` and the Interactivity Request URL to `https://richardslin.com/delphisvision/api/v1/slack/interactivity`. The optional `auth.test` startup check was not built.
- **Seed bank real run (DV-034):** needs `HINDSIGHT_URL` and the key on the server (`make prod-seed-bank`).
- **Re-record classifier fixtures (DV-031, DV-032, DV-081):** the current fixtures are hand-written. Re-record them with the real model and `ANTHROPIC_API_KEY`, then tune `floor`, `auto_apply` and the budget numbers against the golden suite.
- **Load test baseline on Contabo (DV-026):** `make loadtest` against the server.
- **Nightly real-Hindsight job (DV-016):** needs the live server and credentials.
- **Branch protection (DV-016):** make `lint`, `test` and `web` required checks.
- **Synthetic-check alerts (DV-076):** set `DV_ALERT_WEBHOOK_URL`, for example a Slack incoming webhook, in the worker's environment. Until then, alerts are only ERROR log lines.
- **Day-5 checkpoint (DV-052):** review the recording of Script B steps 1 to 4 and sign off.
- **Visual review (DV-077, DV-090):** review the usage meter screenshots (`web/docs/screenshots/usage-*.png`) and do the polish pass.
- ~~**Replay default (DV-069)**~~ Done 2026-12-05: with no revision in the session, Replay pins D-004. `DECISIONS.md` Sandbox now matches its Design section, which keeps the Replay button.
- **`/live` web route:** the backend side of the Slack owner sandbox is built (ingest, prompts, interactivity, reset). No issue in `TASKS.md` builds the unlisted `/delphisvision/live` page that `ACCEPTANCE.md` Script B watches, and `web/app/` has only the visitor page.
- **Rehearsals (DV-082):** run Script A with someone new, Script B twice and drills C1 to C12, then revise these docs with what they find.
