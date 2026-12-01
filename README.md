# Delphi's Vision

A live decision observatory. When someone in Slack says "actually, let's push the launch back a month," the system finds the decision being revised, proposes the change as a ghost node, waits for a human to approve it, and updates a versioned decision graph in real time, with the evidence trail behind every belief.

**Try it:** (public sandbox URL). Type anything. No login.

## What it shows
- A message is classified as a new decision, a revision, a cancellation, or not a decision.
- A matching decision is found by memory recall, not by thread replies.
- Uncertain changes appear as faded ghost nodes and wait for approval. Nothing in the graph moves without a human.
- Competing revisions to the same decision show side by side and a human picks the winner.
- Selecting any decision opens a synchronized timeline, evidence with confidence, people, and the chain of later decisions that superseded it.
- Works with real Slack (one channel, approval buttons in the channel) or the built-in simulated chat.
- The full interaction is a desktop experience (900 px and wider). Narrower screens get a read-only graph, the selected decision in a bottom sheet and the chat as a full-screen layer.

## Architecture
Message source (Slack or sim chat) goes to FastAPI ingest, then Celery workers (recall, one classifier call, review routing), then Postgres for the graph and Hindsight for retained memory. Events go to a per-visitor Redis stream and reach the browser by server-sent events. Next.js renders the graph with React Flow and ELK.

Notable design choices:
- **Postgres drives the live graph; Hindsight fills evidence behind it.** The graph moves in about a second. Evidence appears when consolidation finishes, and a reconciliation check flags disagreement.
- **Closed-set classifier output.** The worst a hostile message can do is be labeled "not a decision."
- **Origin tags and transaction IDs on every write** prevent bot-reads-bot loops and make Slack redelivery harmless.
- **Monotonic version counters** reject stale or duplicate writes.
- **Contracts as code.** openapi.yaml and JSON Schemas define every boundary, and a drift test fails if the code diverges.
- **Cost guardrails.** Per-visitor usage meter, per-IP session limit, global daily cap.
- **Self-monitoring.** A scripted message runs end to end every ten minutes.

## Repository map
- `contracts/`: `openapi.yaml`, `events.schema.json`, `classifier.schema.json`, `schema.sql`, `ghost-state-machine.md`, `slack-contract.md`, `hindsight-adapter.md`, `config.yaml`
- `seed/`: the fictional company's decision history and the golden test cases
- `SPIKE.md`, `ACCEPTANCE.md`, `TASKS.md`, `SCHEDULE.md`, `DECISIONS.md`: how it was planned and how it is verified

## Running it yourself
One Docker Compose file starts everything (Postgres, Redis, Hindsight, API, workers, web, Caddy). Self-hosting keeps your Slack data on your own machine.

## Roadmap (deliberately not in this version)
Security and tenancy: JWT-bound session contexts, row-level security with partitioned tables, tenant-isolated vector tables, audited break-glass overrides.
Scale: tiered processing with circuit breakers, hierarchical clustering with viewport culling, WebGL macro view, cursor-based backfill sharding, microchunking and sliding windows.
Data quality: confidence calibration, enterprise ontology dictionary, retention and TTL policies, dual vector columns for model upgrades.
Integration and ops: Jira, Postgres LISTEN/NOTIFY invalidation signals, Prometheus/Grafana/OpenTelemetry, aging alerts to Slack, an oracle agent that learns from real history.

## Notes on honesty
Confidence scores are model judgments, not calibrated probabilities. The sandbox runs on a seeded fictional company, and the seed is swappable.
