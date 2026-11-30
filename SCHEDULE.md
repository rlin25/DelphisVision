# Schedule

Approach: spec and contracts frozen first, a one-day Hindsight spike (day 0), then one large build with a gate at day 5. Twelve days of build, two days of buffer. Issue-level detail is in `TASKS.md`; exit tests for the whole system are in `ACCEPTANCE.md`.

Owner-only work (Contabo, Slack app, keys, repo) is Epic 0 in `TASKS.md` and must be finished before day 0.

| Day | Work | Issues | Exit test |
|---|---|---|---|
| 0 | **Hindsight spike** S1 to S11 on the Contabo box. Update adapter and config from the results. Choose the S7 branch (clone, warm pool, or shared seed). | DV-010, DV-011 | `spike-results.md` has every number; adapter has no unresolved `(?)` |
| 1 | Repo skeleton, compose, migrations, seed loader, drift tests, CI, real and fake `MemoryLayer`. | DV-012 to DV-016 | Drift test fails on a deliberate contract break; seed loads 25 decisions |
| 2 | Config, sessions and sandbox provisioning, `POST /messages`, outbox, SSE with catch-up, read endpoints. **Contabo load test.** | DV-020 to DV-026 | S02, S03, S11, S16 pass; 5 simultaneous visitors hold p95 targets |
| 3 | Candidate retrieval with fallback, classifier, golden harness, `process_message`, seed bank builder. | DV-030 to DV-034 | Golden suite meets its pass bar on recorded fixtures; S12, S13 pass |
| 4 | Ghosts, competing groups, approve transaction, reject, expiry, review API, Slack events and prompts. | DV-040 to DV-045 | S01, S04 to S09 pass |
| 5 | Slack interactivity, sim chat, bare graph. **CHECKPOINT.** | DV-050 to DV-052 | Both front doors reach a moving graph; owner signs off on a recording |
| 6 | React Flow and ELK graph; node styles for all states. | DV-060, DV-061 | Seed renders cleanly; ghosts, withdrawn and competing visibly distinct |
| 7 | Zustand store, synced panels, new-version badge, chat panel. | DV-062 to DV-065 | Script A steps 2 to 7 work against real data |
| 8 | Evidence worker, provenance panel, reconciliation. Adversary call. | DV-066, DV-067, DV-068, DV-069, DV-070, DV-078 | Evidence goes gathering → ready; challenge text appears on a ghost; UI matches the reference mock and the revision sequence plays |
| 9 | Usage ledger and meter, rate limits, IP limit, expiry sweep. | DV-071 to DV-073, DV-077 | S10, S15, C7, C10 pass |
| 10 | Timeouts and retry, dead letters, health panel, synthetic check, resting state. | DV-074 to DV-076 | C1, C2, C8 pass |
| 11 | Production deploy, HTTPS, threshold and budget tuning against the real model. | DV-080, DV-081, DV-083 | Public URL up; golden pass bar met with real model |
| 12 | Full rehearsal: Script A with a stranger, Script B twice, drills C1 to C12. Fix blockers. Polish pass. | DV-082, DV-090 | Script A passes unaided |
| 13 | **Buffer.** Slipped work, README, architecture write-up, roadmap. | DV-091 | README readable by a stranger |
| 14 | **Buffer.** Launch: monitor on public URL, final rehearsal, publish repo. | DV-092 | Script A passes on the public URL |

## Gate rules

- **Day 0 gate:** if S1 does not fit on the box after one tier upgrade, stop and reconsider hosting. If S7 lands on the shared-seed branch, record that in `DECISIONS.md` and the README before building further.
- **Day 5 gate:** if one message is not reaching a moving graph by end of day 7, invoke the cut order below at once.
- **Day 10 gate:** if Script A step 1 to 7 does not pass on staging, freeze new features.

## Cut order if time runs short

1. Adversary agent (DV-070); fall back to a seeded challenge on a few ghosts, labeled as such.
2. Health panel detail beyond what the synthetic check needs.
3. Cancellation visual polish.

Never cut: the Slack adapter, ghost nodes, the Postgres-driven live graph, origin and transaction IDs, the outbox.
