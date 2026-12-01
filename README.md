# Delphi's Vision

A live decision observatory. When someone in chat says "actually, let's push the launch back a month", Delphi's Vision finds the past decision being revised, proposes the change as a faded **ghost node**, waits for a human to approve it, and then updates a **versioned decision graph** in real time. A timeline, the evidence behind each version, the people involved and the chain of later decisions update with it.

Messages come from real Slack (one channel, with Approve and Reject buttons in the channel) or from a simulated team chat built into the page. [Hindsight](https://github.com/vectorize-io/hindsight), Vectorize's agent memory, is the memory layer. It finds which decision a message is about and gathers the evidence quotes and belief history behind each approved version.

**Try it:** `https://richardslin.com/delphisvision` (public sandbox; type anything, no login). Each visitor gets a private copy of a fictional startup's six months of decisions. The copy expires after an hour of inactivity.

![The observatory: simulated chat with pending proposals on the left, the decision graph in the middle with gold ghost nodes in the "Proposed now" column, and the selected decision's evidence, people and supersession chain on the right](web/docs/screenshots/design-app-1440.png)

## What it does

1. **A message arrives.** It comes from the sim chat or the Slack channel. Both use the same ingest path.
2. **Memory recall finds candidates.** Hindsight recalls the three decisions the message most likely refers to. Postgres keeps only the active ones. If recall is slow or down, every active decision is used instead, so a message never waits on memory.
3. **One classifier call** labels the message `new_decision`, `revision`, `cancellation` or `not_decision`, picks a target and gives a confidence. The output is a closed set checked against a JSON Schema. The worst a hostile message can do is be labeled "not a decision."
4. **A ghost appears.** It is a proposed next version, drawn dashed and faded next to the decision it would change, with a ten-minute countdown. A second model call, the **adversary**, attaches a one-line challenge ("Marketing already booked the webinars for March…"). Two proposals for the same decision appear side by side as competing ghosts.
5. **A human approves or rejects** with the buttons in the chat or in Slack. Nothing in the graph moves until someone does.
6. **The graph updates live.** On approval, one Postgres transaction bumps the decision's version and writes the events. The browser receives them over server-sent events within about a second.
7. **Evidence fills in behind it.** The approved version is then retained into Hindsight. When consolidation finishes, quotes and belief history appear in the provenance panel. A reconciliation check flags any disagreement between Hindsight and Postgres.

Cancelled decisions stay in the graph, struck through, with their history. If you have a decision selected when a new version arrives, the view stays put and shows a "new version available" badge. It jumps only when your own approval caused the change.

## Architecture at a glance

```
 Slack channel ──► POST /v1/slack/events ─┐
 Sim chat ───────► POST /v1/messages ─────┤  FastAPI (api)
                                          │   length cap, origin drop, rate limit, budget,
                                          │   idempotent insert
                                          ▼
                                   Celery worker (Redis broker)
                                   recall ─► classify ─► ghost      ──► Anthropic (classifier, adversary)
                                      │                               ──► Hindsight (recall)
                                      ▼
                               Postgres (source of truth: decisions, versions, ghosts,
                                         event_log outbox, usage ledger)
                                      │ same transaction as the change
                                      ▼
                       outbox publisher ─► Redis stream per sandbox ─► GET /v1/events (SSE)
                                                                                │
 Approve / Reject (chat or Slack) ─► approve transaction ─┐                    ▼
                                                          └─► retain ─► Hindsight     Next.js web
                                                              (evidence, after commit)  React Flow + ELK
                                                                                        Zustand store
```

- **Postgres drives the live graph. Hindsight fills evidence behind it.** The graph never waits on the memory layer.
- **Transactional outbox.** Events are written in the same transaction as the change, then published to Redis, so a crash between the two cannot lose an event. Each event carries a per-sandbox `version_counter`. The browser drops anything stale or duplicated and resyncs on a gap.
- **Origin tags and transaction IDs on every write.** These stop bot-reads-bot loops and make Slack redelivery and double clicks harmless.
- **Contracts as code.** `contracts/openapi.yaml`, the JSON Schemas and `schema.sql` define every boundary. Drift tests fail if the code diverges from them.
- **Guardrails.** Per-visitor usage meter, per-session rate limits, a per-IP session limit and a global daily cost cap. A synthetic end-to-end message runs every ten minutes; if it keeps failing, the page switches to "demo is resting".

The full write-up, including every event type, the Celery tasks and the guards, is in [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## Run it locally

You need Docker with Compose 2.24 or newer. Python 3.12 and Node 22 are only needed to run the tests outside Docker.

```sh
cp .env.example .env        # fill in PUBLIC_BASE_URL, CLASSIFIER_MODEL, ADVERSARY_MODEL,
                            # HINDSIGHT_URL and SLACK_CHANNEL_ID (the API refuses to start
                            # without them) and ANTHROPIC_API_KEY for the worker
make up                     # Postgres, Redis, api, worker, outbox, warm-pool, sandbox-sweep, web
docker compose exec api python -m dv_api.db.migrate
docker compose exec api python -m dv_api.seed        # SEED_CLOCK=YYYY-MM-DD pins the seed dates
docker compose exec api python -m dv_api.seed_bank   # builds the dv-seed Hindsight bank (spends Hindsight tokens once)
```

If `.env` is missing, `make up` writes one with a random Postgres password. The API is then on `127.0.0.1:8000/delphisvision/api` (OpenAPI docs at `/delphisvision/api/docs`) and the web app is on `127.0.0.1:3000/delphisvision`. The browser calls the API on the same origin, so for the full loop in a browser, put a reverse proxy in front of both, as `deploy/Caddyfile` does in production. To look at the UI without any backend, build the web app in fixture mode:

```sh
cd web && npm ci && NEXT_PUBLIC_DV_FIXTURE=1 npm run dev   # seed graph; add ?fixture=ghosts for pending ghosts
```

Hindsight is not part of the dev stack. Point `HINDSIGHT_URL` at a Hindsight server, or use the opt-in `hindsight` profile in `compose.prod.yaml`. Production deployment (Caddy, HTTPS, backups, restore) is covered step by step in [`deploy/RUNBOOK.md`](deploy/RUNBOOK.md).

## Run the tests

Integration tests use real Postgres and Redis. Hindsight is faked at the `MemoryLayer` protocol, and every model reply comes from a recorded fixture, so no test spends tokens.

```sh
make test     # throwaway Postgres + Redis in a uniquely named Compose project, then pytest
make lint     # ruff check + ruff format --check
```

Without Docker, against a Postgres and Redis you already run:

```sh
pip install -e "api[dev]"
DATABASE_URL=postgresql://USER@127.0.0.1:5432/DB REDIS_URL=redis://127.0.0.1:6379/0 pytest -q
cd web && npm ci && npm run check:api && npm run typecheck && npm run lint:tokens && npm test
```

Each test creates its own database, so parallel runs are safe. The suite includes:

- the contract drift tests (`tests/drift/`);
- the sixteen named scenarios S01 to S16 from `ACCEPTANCE.md` (`tests/scenarios/`), covering competing revisions, duplicate delivery, simultaneous approvals, ghost expiry, recall outage, garbage classifier output, sandbox isolation and outbox crash recovery;
- the golden classifier harness (`python -m dv_api.golden`), which scores `seed/golden-cases.json`.

CI runs `lint`, `test` and `web` on every PR (`.github/workflows/ci.yml`).

## Repository layout

| Path | What is there |
| --- | --- |
| `api/dv_api/` | FastAPI app (`main.py`), ingest, reviews, reads, SSE, Slack adapter, outbox, sandboxes, usage, health |
| `api/dv_api/worker/` | Celery app, `process_message` (steps a to i), sweeps and task bindings |
| `api/dv_api/classifier/` | Classifier prompt, schema validation and the Anthropic model client |
| `api/dv_api/memory/` | `MemoryLayer` protocol, the Hindsight HTTP adapter, the in-memory fake, call metrics |
| `api/dv_api/db/` | Migration runner; `0001_schema.sql` is a byte-for-byte copy of `contracts/schema.sql` |
| `web/` | Next.js app: graph (`components/graph`), chat, panels, health, revision animation; Zustand store in `lib/store` |
| `contracts/` | `openapi.yaml`, `events.schema.json`, `classifier.schema.json`, `schema.sql`, `ghost-state-machine.md`, `slack-contract.md`, `hindsight-adapter.md`, `config.yaml` (every tunable) |
| `seed/` | The fictional company's decision history (`seed.json`) and the golden test cases |
| `design/` | Design brief, `tokens.css` (the only colors and sizes the UI may use), reference mock |
| `tests/` | pytest suite: unit, integration, scenarios, drift, Slack fixtures, recorded model replies |
| `deploy/` | Caddyfile, Postgres backup script, production runbook, static portfolio page |
| `spike/` | The Day-0 Hindsight spike that measured clone, recall and consolidation (`SPIKE.md`) |
| `tools/` | Load test, fixture builders, and the dispatcher that ran the build agents |
| `docs/` | [Architecture](docs/ARCHITECTURE.md), [build log](docs/BUILD-LOG.md), [roadmap](docs/ROADMAP.md) |
| `DECISIONS.md`, `TASKS.md`, `SCHEDULE.md`, `ACCEPTANCE.md`, `DEPLOY.md` | How it was planned, built and verified |

## Notes on honesty

Confidence scores are model judgments, not calibrated probabilities. The sandbox runs on a seeded fictional company called Tidewell, and the seed is swappable. The classifier fixtures in the test suite are hand-written in the shape of real replies; re-recording them against the live model is an open item in the [build log](docs/BUILD-LOG.md#owner-only-items).

## Roadmap

Security and tenancy, scale, data quality and integrations are deliberately left out of this version. See [`docs/ROADMAP.md`](docs/ROADMAP.md).

## License

No license has been chosen yet, so all rights are reserved for now.
