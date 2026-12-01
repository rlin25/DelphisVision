# Architecture

This document describes the system as the code in `api/dv_api/` and `web/` builds it. The contracts in `contracts/` are the source of truth for every boundary. Where this page names a rule, the contract section that fixes it is given in brackets, for example [state machine §3] for `contracts/ghost-state-machine.md` section 3.

## Components

| Component | Where | Runs as | Job |
| --- | --- | --- | --- |
| API | `api/dv_api/main.py` and route modules | `api` (uvicorn) | Every HTTP route, mounted under `/delphisvision/api`. Contract routes sit under `/v1`. Startup validates `contracts/config.yaml` and refuses to start, naming every bad key, if anything is wrong. |
| Message worker | `api/dv_api/worker/` | `worker` (`celery -A dv_api.worker worker --beat`) | Runs `process_message` and every background task. An embedded beat schedules the sweeps. It shares one image and one config loader with the API. |
| Outbox sweeper | `api/dv_api/outbox.py` | `outbox` (`python -m dv_api.outbox`) | Republishes `event_log` rows whose publish after commit never happened. |
| Warm pool | `api/dv_api/warm_pool.py` | `warm-pool` | Keeps `hindsight.clone.warm_pool_size` (3) sandboxes provisioned so a new visitor starts at once. Reaps reservations stranded by a crash. |
| Sandbox sweep | `api/dv_api/sandbox_sweep.py` | `sandbox-sweep` | Expires visitor sandboxes idle for an hour, then deletes their rows, Redis stream and Hindsight bank. |
| Postgres | `contracts/schema.sql` | `postgres` | Source of truth: sandboxes, sessions, decisions, versions, ghosts, review actions, messages, the `event_log` outbox, the usage ledger, dead letters, evidence rows. |
| Redis | | `redis` | Celery broker, one event stream per sandbox (`sbx:{sandbox_id}:events`), rate-limit windows, the synthetic-check state, memory-layer call metrics, the IP-hash salt. |
| Hindsight | `api/dv_api/memory/` | external, or the opt-in `hindsight` profile | Memory layer behind the `MemoryLayer` protocol. It provides candidate recall, the per-visitor bank clone, retain, and evidence quotes with observation history. |
| Anthropic | `api/dv_api/classifier/`, `api/dv_api/adversary.py` | called from the worker | One classifier call per message and one adversary call per ghost. Both go through the `ModelClient` protocol. Tests use `RecordedModelClient`. |
| Slack adapter | `slack.py`, `slack_interactivity.py`, `slack_prompts.py` | inside the API and worker | Events API ingest, Approve and Reject buttons, review prompts posted and updated with `chat.update`. |
| Web | `web/` | `web` (Next.js, `basePath: /delphisvision`) | Graph (React Flow with ELK layout), sim chat, drawer panels, timeline, health panel, usage meter, revision animation. One Zustand store feeds every panel. |
| Caddy | `deploy/Caddyfile`, `compose.prod.yaml` | `caddy` (production only) | HTTPS. Routes `/delphisvision/api/*` to the API and the rest of `/delphisvision` to web, with proxy buffering off for SSE. |

### Module boundaries

- Application code depends only on `dv_api.memory.protocol.MemoryLayer`. Two classes implement it: `HindsightMemoryLayer` (the HTTP adapter, standard library only, one retry on timeout or 5xx) and `InMemoryMemoryLayer` (the test fake). `memory_from_config` wraps either one in `InstrumentedMemoryLayer`, which records call counts and recall latency in Redis for the health panel.
- The API sends Celery tasks by name (`dv_api.enqueue`, `review.enqueue_retain_version`) and never imports task code. The dependencies it calls (`memory`, `enqueue_message`, `enqueue_retain`, `enqueue_prompt_sync`, `publisher`) sit on `app.state`, so tests replace them.
- The web app's API types are generated from `contracts/openapi.yaml` (`npm run gen:api`). CI fails if they drift (`npm run check:api`). Event types are hand-written in `web/lib/store/events.ts` from `events.schema.json`.

## HTTP surface

All paths are under `/delphisvision/api`. The contract is `contracts/openapi.yaml`.

| Route | Module | Purpose |
| --- | --- | --- |
| `GET /healthz` | `main.py` | Process liveness for Compose. Not the health panel. |
| `POST /v1/session` | `sessions.py` | Starts or resumes the visitor's sandbox. Sets the `dv_session` cookie (`Path=/delphisvision`). Returns suggested prompts and usage. |
| `POST /v1/messages` | `messages.py` | Ingests a sim chat message (202), or returns the original result for a repeated `transaction_id`. |
| `POST /v1/messages/{id}/retry` | `messages.py` | The "couldn't process, try again" button. Re-queues a `failed` message. |
| `POST /v1/reviews/{ghost_id}` | `reviews.py` | Approve or reject from the sim chat. Idempotent on `transaction_id`. |
| `GET /v1/graph` | `reads.py`, `graph.py` | Graph snapshot from one `REPEATABLE READ` transaction, with `last_event_id`. |
| `GET /v1/decisions/{id}` | `reads.py`, `graph.py` | Decision detail: versions, people, evidence, supersession. |
| `GET /v1/usage` | `reads.py`, `usage.py` | The visitor's meter and the global cap state. |
| `GET /v1/health` | `health.py` | Health panel data. It always answers 200: it reports an outage rather than being one. |
| `GET /v1/events` | `events.py` | The sandbox event stream over SSE, with `Last-Event-ID` catch-up, a heartbeat every 15 s and `system.resync`. |
| `POST /v1/slack/events` | `slack.py` | Slack Events API. Checks the signature, answers `url_verification`, filters, then ingests into the owner sandbox. |
| `POST /v1/slack/interactivity` | `slack_interactivity.py` | Slack Approve and Reject button callbacks. |

## Sandboxes

Each visitor gets a sandbox: a full copy of the seed rows in Postgres plus a Hindsight bank cloned from the consolidated `dv-seed` bank, so a new visitor costs no model calls [state machine §8]. Admission (the per-IP limit, the cap of 6 active visitor sandboxes and the claim of a warm sandbox) runs in one transaction under one advisory lock (`sandboxes.py`). Other kinds of sandbox are `seed` (the source of copies), `slack` (the owner sandbox fed by Slack, bank `dv-slack-live`, which never expires and is reset by `make reset-live`) and `synthetic` (the hidden sandbox the self-check uses).

## The flow: message → classify → ghost → review → version → evidence

### 1. Ingest (`messages.py`, `slack.py`) [state machine §1 steps 1 to 5]

1. `origin = system` is Delphi's own output coming back. It gets 204 and nothing is stored, which stops bot-reads-bot loops.
2. Text over 500 characters gets 413. Nothing is stored and no model is called.
3. Per-session rate limits (Redis fixed windows) and the budget are checked. A refusal is 429 with `rate_limited` or `at_capacity`, plus `Retry-After` when the wait is known.
4. The `messages` row is inserted as `queued`. A repeated `transaction_id` (or a repeated Slack `ts`) returns the stored message and is not queued again.
5. After commit, the API sends `dv.process_message(message_id)`. If the broker refuses it, the row stays `queued` and the stale sweep picks it up.

Slack events answer 200 at once (Slack allows 3 seconds). The adapter then drops messages from bots, from its own app or with a subtype (edits, joins), and messages from other channels, and inserts into the owner sandbox through the same `insert_message`.

### 2. Process (`worker/process.py`, `dv.process_message`) [state machine §1 steps a to i]

- **a. Claim.** `queued` becomes `processing` in its own commit. A second delivery finds nothing to claim and stops.
- **b. Candidates** (`candidates.py`). Hindsight recall runs under a 2 s hard deadline. Postgres resolves the result to active decisions in the sandbox, in recall order, and cuts the list to 3. If recall fails, times out or resolves nothing, every active decision (up to 40) is used instead. A change in recall health is recorded as `system.degraded`.
- **c to e. Classify** (`classifier/classify.py`). One call. Visitor text and candidate statements go into the user turn as escaped JSON data, never as instructions. The reply must be exactly one JSON object valid against `classifier.schema.json`, and its target must be one of the candidates. Anything else becomes `not_decision` with `dropped` set. The call writes its usage ledger row. A result below the confidence floor (0.40) is dropped with a chat reply.
- **f. Pending cap.** At 8 pending ghosts in a sandbox, a new proposal is refused with a reply, and its cost is released from the meter.
- **g. Ghost** (`ghosts.py`). The `pending` ghost is inserted with `base_version` read from the target at that moment, an expiry ten minutes out, and the candidate source and matches (the "Hindsight matched D-004" line). It emits `ghost.proposed`, and `ghost.competing` for the whole group when the target already has pending ghosts.
- **h to i.** The ledger row, the message outcome, the ghost, the meter update and the outbox rows all commit together. Then the sandbox's events are published. After commit the worker queues `dv.adversary_challenge(ghost)` and, for the owner sandbox, `dv.slack_sync_prompt(ghost)`.

Failures: any exception other than a model-call failure gets one retry of steps b to i. When attempts run out, the message becomes `failed`, a `dead_letters` row is written (this table is the dead letter queue), and `message.failed` is emitted with reason `timeout`, `memory_layer_down` or `model_error`. A failed attempt is not charged unless `budget.count_failed_attempts` is set. Celery's soft limit is derived from the config's timeouts (`worker/app.py: task_time_limits`).

### 3. Adversary (`adversary.py`, `dv.adversary_challenge`)

The adversary makes one model call per ghost, never per message. A transaction-scoped advisory lock on the ghost, plus the ledger row, means a redelivered task never calls again. The challenge is cleaned, cut to 280 characters, stored on the ghost and emitted as `adversary.challenge`. There is no call when the ghost is no longer pending or the global daily cap is reached. Approve and reject never wait on it.

### 4. Review (`reviews.py`, `slack_interactivity.py`, `ghost_lifecycle.py`, `review.py`) [state machine §2 to §5, §7]

Both review paths, sim chat and Slack buttons, call the same functions.

- **Claim** (`claim_review`). The first statement inserts `review_actions` keyed on `(sandbox_id, transaction_id)`. A repeat gets the first result back with `duplicate` set, and nothing is written or published again. The ghost row is then locked `FOR NO KEY UPDATE` and its status and expiry are checked. An overdue ghost is expired on the spot.
- **Reject.** The ghost becomes `rejected` and `ghost.rejected` is emitted. If its competing group falls to one, `ghost.competing` is emitted again with an empty list.
- **Approve** (`approve_ghost`, the critical transaction [state machine §3]). Locks are always taken in this order: the ghost, then the target decision, then the sandbox row. The checks run, then:
  - a revision appends version `base_version + 1` and bumps `current_version` (`decision.revised`);
  - a cancellation marks the decision `withdrawn` and keeps its history (`decision.withdrawn`);
  - a new decision allocates the next `D-nnn` (`decision.created`).

  A stale `base_version` resolves the ghost as `target_moved`. Competing losers are locked `SKIP LOCKED` and become `lost_to_competing` (`ghost.rejected`). A `decision_evidence` row is written as `gathering`. Everything commits in one transaction. After commit, the events are published and `dv.retain_version` is queued. Nothing goes to Hindsight before approval.
- **Expiry** (`dv.expire_ghosts`, every 15 s). Overdue `pending` ghosts become `expired` (`ghost.expired`, reason `expired_never_reviewed`), one sandbox per transaction.

### 5. Live update (`outbox.py`, `events.py`, `web/lib/store/`) [state machine §6]

- `write_event` inserts an `event_log` row in the caller's transaction, with `seq` from the sandbox's counter. Events of one sandbox therefore commit in `seq` order, with no gaps.
- `publish_sandbox` appends unpublished rows to `sbx:{sandbox_id}:events` with the explicit Redis ID `{seq}-0`. If a publisher dies after `XADD`, the retry is refused by Redis and the row is simply marked published, so each event lands exactly once. The `outbox` sweeper retries anything left unpublished every 5 s.
- `GET /v1/events` streams entries as SSE. The SSE `id` is the Redis ID, so `Last-Event-ID` resumes exactly. A trimmed or reprovisioned stream sends `system.resync`.
- In the browser, the store subscribes first and then fetches `/graph`, dropping events the snapshot already covers. A global guard on `version_counter` and a per-decision guard on `payload.version` drop duplicates and stale events. A gap triggers a snapshot refetch. The selected decision stays put; the "new version available" badge shows unless `caused_by_visitor` is set.

### 6. Evidence (`evidence.py`) [hindsight adapter: Evidence lifecycle; state machine §9]

- `dv.retain_version(sandbox, decision, version)` retains the approved version into the sandbox's bank once and records the retain on the evidence row. On a second `MemoryLayerError` the evidence becomes `unavailable`.
- `dv.watch_evidence` polls `evidence_for` every 2 s. Each poll is its own task with a `countdown`, so no worker sleeps. On `ready` it stores the quotes and history, computes `reconciled` (whether Hindsight agrees with the Postgres version) and emits `evidence.ready` in the same transaction. After 60 s it gives up and marks the evidence `unavailable`, without emitting an event.
- `dv.resume_evidence` runs at worker start and every 30 s. It re-queues lost retains and dead watches.
- The provenance panel is built from Postgres versions and quotes. Hindsight's observation history is shown when present. It shows "gathering evidence" until consolidation finishes. Reconciliation failures appear as `reconciliation_flags` on the health panel.

## Celery tasks

| Task | Arguments | Trigger |
| --- | --- | --- |
| `dv.process_message` | `message_id` | after ingest commits; stale sweep |
| `dv.adversary_challenge` | `ghost` | after a ghost commits |
| `dv.retain_version` | `sandbox_id, decision_id, version` | after an approve commits |
| `dv.watch_evidence` | `sandbox_id, decision_id, version, errors=0` | after a retain, then itself with a countdown |
| `dv.slack_sync_prompt` | `ghost_id` | after a ghost commits or a Slack review (owner sandbox only) |
| `dv.sweep_stale_messages` | none | beat, every 30 s: re-enqueue `queued` rows older than 60 s; fail abandoned `processing` rows into dead letters |
| `dv.slack_sync_prompts` | none | beat, every 5 s: re-render owner-sandbox prompts from ghost state, `chat.update` on change |
| `dv.expire_ghosts` | none | beat, every 15 s |
| `dv.synthetic_check` | none | beat, every 600 s |
| `dv.resume_evidence` | none | beat, every 30 s, and at worker start |

## Events

Every event uses the envelope in `contracts/events.schema.json`: `event_id` (Redis ID), `sandbox_id`, `type`, `version_counter` (`event_log.seq`), `origin`, `transaction_id`, `ts`, `payload` and an optional `caused_by_visitor`.

| Type | Emitted by | When |
| --- | --- | --- |
| `ghost.proposed` | `ghosts.create_ghost` (worker) | a classifier result becomes a pending ghost |
| `ghost.competing` | `ghosts` | a ghost joins a group of pending ghosts on one target, or a group falls back to one survivor |
| `ghost.rejected` | `ghost_lifecycle`, `review` | reason `rejected`, `lost_to_competing` or `target_moved` |
| `ghost.expired` | `ghost_lifecycle` (sweep or review) | reason `expired_never_reviewed` |
| `decision.created` | `review.approve_ghost` | a `new_decision` ghost approved |
| `decision.revised` | `review.approve_ghost` | a `revision` ghost approved; new version |
| `decision.withdrawn` | `review.approve_ghost` | a `cancellation` ghost approved |
| `adversary.challenge` | `adversary` | the challenge for a ghost is stored |
| `evidence.ready` | `evidence` | consolidation finished; quotes and `reconciled` |
| `message.failed` | `worker/process`, `worker/sweep` | a message dead-lettered (`timeout`, `memory_layer_down`, `model_error`) |
| `usage.updated` | `usage.record_usage` | a counted ledger row moves a session's meter (`ok`, `near_cap`, `at_capacity`) |
| `system.degraded` | `candidates` | recall health changes (`slow`, `down`, `ok`) |
| `system.resync` | `events` (per connection), `reset_live` | stream trimmed past `Last-Event-ID`, or sandbox reprovisioned |

There is no event for a dropped message. The chat learns that a message was "not a decision" by re-posting the same `transaction_id`, which returns the stored status without a new model call.

## Guards

| Guard | Where | Behavior |
| --- | --- | --- |
| Message length | `messages.py`, `slack.py` | Over 500 characters: 413 for the sim chat; dropped and logged for Slack. No model call. |
| Loop prevention | `messages.py`, `slack.py`, `slack_interactivity.py` | `origin = system` is dropped. Slack messages from bots or this app are ignored. Writes are idempotent on `transaction_id`. For Slack this is `uuid5(DELPHI_NAMESPACE, "{team_id}:{event_id}")`, plus a unique `(sandbox_id, slack_ts)` index. |
| Message rate limits | `ratelimit.py` | 6 a minute and 40 an hour per session, in Redis fixed windows. A refused request is uncounted. If Redis is down, messages pass (the budget still bounds spend). |
| Review rate limit | `ratelimit.py`, `reviews.py` | 20 review actions a minute per session. |
| New sessions per IP | `sandboxes.py`, `sessions.py` | 5 an hour per address. Counted in Postgres from a salted hash of the address. The address is the last `X-Forwarded-For` entry, trusted only from a private peer. |
| Visitor capacity | `sandboxes.py` | At most 6 active visitor sandboxes. Extra visitors get the friendly "demo is at capacity" answer. |
| Session budget | `usage.py` | $0.15 per session. The meter warns at 80 percent (`near_cap`). At the cap, new messages get 429 `at_capacity`. Spend is always summed from `usage_ledger`. |
| Global daily cap | `usage.py` | $5.00 per UTC day across all sandboxes, Slack included. At the cap, new messages are refused with `Retry-After` until midnight UTC, and the adversary is skipped. Viewing keeps working. |
| Pending-ghost cap | `worker/process.py` | 8 pending ghosts per sandbox. Over the cap the proposal is refused with a reply and released from the meter. |
| Closed-set output | `classifier/classify.py` | Anything off-schema, or targeting a non-candidate, becomes `not_decision`. Only active decisions can be targeted. |
| Timeouts and retry | `worker/app.py`, `messages.py` | A short timeout plus one retry, then `message.failed` and the retry button. Failed attempts are not charged. |
| Synthetic check | `synthetic.py` | Every 10 minutes, the real pipeline runs `monitoring.synthetic_message` in the hidden sandbox and checks that a ghost was proposed, then rejects it. 2 failures in a row send an alert (ERROR log, plus `DV_ALERT_WEBHOOK_URL` if set). 2 failures in a row also put the demo to rest. Not counted in the budget. |
| Resting state | `health.py`, `sessions.py`, `web/components/health/RestingBanner.tsx` | `demo_state = resting` when Postgres or Redis does not answer, or the synthetic check is failing. New visitors get 503 `resting`, returning visitors see the banner. One passing check ends it. |
| Degraded badge | `health.py`, `web/components/health/DegradedBadge.tsx` | Shows when the memory layer, the model provider or the queue is slow or down. The health panel also shows `slack: degraded` when a review prompt failed to post in the last ten minutes. |
| Slack signature | `slack.py` | HMAC over the raw body, 300 s timestamp tolerance. A missing secret, stale timestamp or bad signature gets 401. Only `slack.channel_id` is honored. |

## Configuration and secrets

Every tunable is in `contracts/config.yaml`. `${VAR}` placeholders come from the environment. The loader (`config.py`) validates the result against strict models, and the API, worker and sweeps refuse to start on a bad value. Secrets (`ANTHROPIC_API_KEY`, `HINDSIGHT_API_KEY`, `SLACK_SIGNING_SECRET`, `SLACK_BOT_TOKEN`, `DV_ALERT_WEBHOOK_URL`) are read from the environment only and are never logged. `.env.example` lists every variable with no values.

## Testing strategy

- **Integration tests** use real Postgres and Redis. Each test gets its own database.
- **Hindsight** is faked at the protocol (`memory/fake.py`). `tests/hindsight_stub.py` runs the real HTTP adapter against the request shapes the spike measured. One contract suite (`tests/test_memory_contract.py`) runs against both, and against a live server when `HINDSIGHT_URL` is set.
- **Model calls** are replayed from `tests/fixtures/` by `RecordedModelClient`.
- **Scenarios S01 to S16** (`tests/scenarios/`) cover the race and failure cases in `ACCEPTANCE.md`. Drift tests (`tests/drift/`) compare the code with every contract. The failure drills are in `tests/test_failure_drills.py`.
- **Web**: vitest unit and component tests, `lint:tokens` (no raw colors or pixel values outside `design/tokens.css`), and `check:api` for generated-type drift.
