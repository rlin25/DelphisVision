# Roadmap

This version does one thing well: a chat message revises a past decision, a human approves it, and the graph updates live with its evidence. Everything below was left out on purpose. Items come from the roadmap in `DECISIONS.md` and the follow-ups noted in the build PRs (`docs/BUILD-LOG.md`).

## Before and at launch
- Rehearsals (DV-082): Script A with someone new, Script B twice, drills C1 to C12.
- Tune the floor, auto-apply threshold and budget against the golden suite with the real model (DV-081).
- Visual polish (DV-090), then launch on the public URL (DV-092).
- The unlisted `/live` page that shows the Slack-fed sandbox.

## Next, small and concrete
- A `message.dropped` event, so the chat no longer has to poll to learn that a message was "not a decision".
- An `auth.test` check of the Slack bot token at startup.
- shadcn/ui primitives, once a real dialog or popover is needed.
- Confidence calibration, so scores become probabilities rather than model judgments.

## Security and tenancy
JWT-bound session contexts. Row-level security with partitioned tables. Tenant-isolated vector tables. Audited break-glass overrides for provenance.

## Scale
Tiered processing with circuit breakers. Hierarchical clustering with viewport culling, and a WebGL macro view for large graphs. Cursor-based backfill sharding for importing history. Parent-child linking, sliding windows, granular task manifests and microchunking.

## Data quality
An enterprise ontology dictionary. Retention and TTL policies. Dual vector columns for model upgrades.

## Integration and operations
Jira integration. Postgres LISTEN/NOTIFY invalidation signals. Prometheus, Grafana and OpenTelemetry. Aging alerts to Slack for decisions nobody has revisited. An oracle agent that learns from real decision history instead of the seeded one.
