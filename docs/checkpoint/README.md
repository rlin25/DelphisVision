# DV-052 checkpoint recording

The day-5 checkpoint (TASKS.md DV-052; ACCEPTANCE.md Script B steps 1 to 4). One sim message and
one Slack message each go through the real API, the real worker code and the real web app, and the
graph moves. **The owner watches the two videos and signs off.** If the checkpoint fails, invoke the
cut order in `SCHEDULE.md`.

| File | What it shows (1440x900, about 17 s each) |
|---|---|
| [`sim-chat.webm`](sim-chat.webm) | Visitor sandbox. "Actually, let's push the launch back a month" is typed in the chat. A ghost (proposed v4 of *Public launch date*) appears in the graph and as a pending card with a countdown. Approve is clicked. The node becomes v4, v3 is superseded, and the drawer and timeline follow it (the visitor caused it). |
| [`slack.webm`](slack.webm) | Owner sandbox, the one Slack feeds. A signed Slack `event_callback` with the same text goes to `POST /v1/slack/events`. The ghost appears in the owner graph, and the review prompt is posted (`chat.postMessage`, recorded by the fake Slack). A signed `block_actions` Approve is sent **twice at once**, like a double click, to `POST /v1/slack/interactivity`. The graph moves once (D-004 at v4, 4 versions). The prompt is replaced with "Approved by <@U0123ABC>. Public launch date is now v4." (`chat.update`). |

Stills: [`sim-chat-end.png`](sim-chat-end.png), [`slack-ghost.png`](slack-ghost.png), [`slack-end.png`](slack-end.png).
The captions at the bottom of each video are an overlay added by the recorder. They are not part of the app.

## Script B steps 1 to 4: what is covered

1. **Reset to seed.** The harness runs the real `reset_live` (what `make reset-live` runs) against a freshly seeded database before recording, so the owner graph starts at the seed (D-004 at v3).
2. **Type in Slack.** Real `/v1/slack/events` handler with signature check, filtering and ingest into the owner sandbox. The Slack client is not real: the body is `tests/slack/fixtures/message_plain.json` with a fresh `event_id` and `ts`, signed by the recorder.
3. **Ghost and prompt.** The ghost reaches the browser over SSE. The prompt is rendered by the real `slack_prompts.sync_prompt`, and the fake Web API records it instead of posting it to a channel.
4. **Approve in Slack.** Real `/v1/slack/interactivity` handler. The prompt replacement text comes from the real code. The graph shows v4 as solid. The recording does not cover the "selected decision stays put, with the new version available badge" variant.

## What is faked (local demo only)

| Piece | Stand-in | Where |
|---|---|---|
| Classifier model | `DemoModelClient` replays the `example_output` of the golden case with the same text (`seed/golden-cases.json`), the replies `tests/test_sim_loop.py` uses. Other text gets a recorded `not_decision`. No model is called and no API key is read. | `tools/demo/serve.py` |
| Candidate recall | The worker uses the contract's `all_active` fallback mode. The fake memory's word-overlap recall misses loose phrasings, and the recorded replies assume their target was offered. | `tools/demo/serve.py` |
| Hindsight | `InMemoryMemoryLayer` (the tests' fake). The seed bank is built into it with `dv_api.seed_bank.run`, and the owner bank is cloned by `reset_live`. | |
| Slack Web API | `FakeSlack` records `chat.postMessage` / `chat.update`. The log is at `GET /__demo/slack`. | |
| Slack (inbound) | The real endpoints. Requests are signed with the demo-only secret `dv-demo-signing-secret-not-real`, which the harness sets as `SLACK_SIGNING_SECRET` in its own process. | `tools/demo/record.mjs` |
| Celery | A thread pool in the API process runs `process_message`, `retain_version`/`watch_evidence` and the Slack prompt sync. The adversary is off, because it would need its own fixtures. | |
| `/live` route | The web app has no `/live` page yet, so a fixed observer session `00000000-0000-4000-8000-0000000d0052` is bound to the owner sandbox. The harness patches the two visitor-only session lookups (`sessions._resume`, `reads.active_sandbox`) for that one ID. | |
| Caddy | One loopback port: `/delphisvision/api/*` is the FastAPI app, and every other path is proxied to `next start`. | |

Nothing above ships. `tools/demo/serve.py` refuses to start unless `DV_DEMO=1`, and production never sets it or imports `tools/`.

## Re-run it

You need a local Postgres (a role that may create databases), Redis, Node 22 with `web/node_modules` installed (`cd web && npm ci`), and Playwright for Node. Do not use `make up`.

```sh
# shell 1: drops and recreates database dv_demo, seeds it, builds web/ if needed, serves :8052
make demo-local DEMO_PYTHON=/path/to/venv/bin/python \
  DEMO_DATABASE_URL=postgresql://dvtest@127.0.0.1:5432/dvtest \
  DEMO_REDIS_URL=redis://127.0.0.1:6379/11
# shell 2: records both videos into docs/checkpoint/
make demo-record          # PLAYWRIGHT_MODULE=/path/to/playwright/index.mjs if not the global install
```

Open http://127.0.0.1:8052/delphisvision to try it by hand. Golden-case texts produce ghosts, for example "Let's go back to Stripe for billing". To see the owner sandbox, set the cookie `dv_session=00000000-0000-4000-8000-0000000d0052` (path `/delphisvision`). Restart `make demo-local` to reset everything. Options: `--port`, `--next-port`, `--build` (force `next build`), `--no-web`, `--worker-delay` (default 1 s, so the ghost does not appear instantly).
