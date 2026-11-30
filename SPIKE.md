# Day 0: Hindsight Spike

**Timebox:** one working day, run on the Contabo box from the start (the box's performance is one of the things being tested).
**Goal:** replace every assumption about Hindsight with a measured fact before the spec freezes. Results go in `spike-results.md`, then into `contracts/hindsight-adapter.md` and `contracts/config.yaml`.

## What the published API already confirms

Source: Hindsight's OpenAPI file (`docs.hindsight.vectorize.io/openapi.json`) and docs pages, read 28 Nov 2026. Only the first ~300k of the file's ~800k characters were readable, so **endpoint paths are confirmed but request and response field shapes mostly are not**.

| Need | Endpoint (all under `/v1/default`) | Confirmed |
|---|---|---|
| Create a bank | `PUT /banks/{bank_id}` (`create_or_update_bank`) | path |
| Delete a bank | `DELETE /banks/{bank_id}` | path |
| Retain | `POST /banks/{bank_id}/memories`, body `items[]` with `content`, `context`, `timestamp`; `"async": true` returns an `operation_id` | path, 3 item fields |
| Recall | `POST /banks/{bank_id}/memories/recall`, body `query`, `types` (`world`, `experience`, `observation`), `trace`, `query_timestamp` | path, 4 fields |
| One memory | `GET /banks/{bank_id}/memories/{memory_id}` (has `consolidated_at`) | path |
| Observation history | `GET /banks/{bank_id}/memories/{memory_id}/history` (`get_observation_history`, "change history with source facts resolved") | path |
| Consolidate | `POST /banks/{bank_id}/consolidate` (optional `observation_scopes`); also runs automatically after retain | path |
| Operation status | `GET /banks/{bank_id}/operations/{operation_id}` | path |
| **Clone a bank** | `POST /banks/{bank_id}/clone` with `target_bank_id`, `include_data`, `include_bank_config`, `include_history` | path, 4 params |
| Transfer | `POST /banks/{bank_id}/transfer/export`, `.../transfer/import` (`mode`, `target_bank_id`, `include_*`) | path |
| Bank config | `GET/PATCH /banks/{bank_id}/config`; fields include `enable_observations`, `observations_mission`, `retain_extraction_mode` (`concise`, `verbose`, `custom`, `verbatim`, `chunks`) | field names |
| LLM usage | `GET /banks/{bank_id}/llm-requests` and `.../llm-requests/stats` | path |
| Readiness | `GET /health/ready` (outside `/v1/default`) | path |

Self-hosting: image `ghcr.io/vectorize-io/hindsight:latest`, API on 8888, UI on 9999, `HINDSIGHT_API_LLM_PROVIDER` and `HINDSIGHT_API_LLM_API_KEY` required, PostgreSQL with pgvector as production storage (embedded `pg0` is the quick-start default).

**Two consequences already visible:**
1. Retain and consolidation both call an LLM, so every approved change costs tokens. That is why retain happens only on approval, never per message, and why the usage ledger counts Hindsight calls.
2. A `clone` endpoint exists, so the per-visitor bank design is plausible. Whether it is fast, copies observations and history, and makes zero LLM calls is unverified.

## Harness

`spike/` automates S0 to S11 (`python3 spike/run_spike.py`), downloads the server's real request shapes (S0), and writes `spike-results.md` with a verdict per experiment and recommended `config.yaml` values. See `spike/README.md`. The table below is what it measures and why; it can also be run by hand with curl.

## Experiments

Run in order. Record the raw number for each, not just pass or fail.

| # | Question | How | Pass | If it fails |
|---|---|---|---|---|
| S1 | Does it run on the box, and what does it cost in RAM idle? | `docker run` the image with the LLM env vars (use the cheapest capable model and write down which). Hit `/health/ready`. Read RAM from `docker stats`. | Ready in under 2 min, idle RAM under 3 GB | Choose a bigger Contabo tier or external Postgres via the project's compose file |
| S2 | Can we create a bank with the config we want? | `PUT /banks/dv-test` with `enable_observations: true`, an `observations_mission` about "decisions and how they changed", and `retain_extraction_mode: verbatim`. Read it back with `GET .../config`. | Config persists as sent | Adjust to the actual schema; if `verbatim` is rejected, use `concise` and re-run S3 |
| S3 | What does one retain cost? | Retain 5 seed statements with `async: false`, in `verbatim` and again in `concise`. After each, read `.../llm-requests/stats`. | Record LLM calls and tokens per retain, per mode | If `verbatim` still makes one call per item, assume that cost in the budget |
| S4 | Can a decision ID survive the round trip? | Retain with the ID in `context` (for example `decision:D-004 v2`). Also try `tags`, `metadata` and `document_id` if the schema accepts them. Recall and see which fields come back. | Some field returns the ID reliably, or it is parseable from the text | Fall back to parsing `[D-004 v2]` out of the retained text |
| S5 | Does recall find the right decision for a loose message? | Retain all 25 seed decisions' current statements. Run the 13 revision messages G01 to G13 from `seed/golden-cases.json` through recall (`types: ["observation"]`, then `["world"]`). Count how often an acceptable target is in the top 3. | At least 11 of 13 | Set `classifier.candidates.mode: all_active` (pass every active decision to the classifier, ordered by recall rank). Say so honestly in the README |
| S6 | How long until a retained revision is consolidated, and what does history look like? | Retain a revision of D-004 (original, then v2, v3, then a new v4). Poll `GET .../memories/{id}` until `consolidated_at` is set. Then call `.../history`. | Median under 30 s; history shows earlier states and source quotes | If slow, call `POST .../consolidate` right after retain. If history is missing or useless, the provenance panel builds from Postgres versions and uses Hindsight only for quotes |
| S7 | **Does clone work, fast, with no LLM calls, and keep observations and history?** | Build the seed bank (S5 data plus consolidation). Note `llm-requests/stats`. `POST .../clone` with all three `include_*` flags true. Compare stats. Run recall and `.../history` on the clone. Retain into the clone and confirm the source bank is unchanged. | Under 3 s, zero new LLM calls, recall and history work, isolation holds | See fallback ladder below |
| S8 | Does delete clean up? | `DELETE` the clone. Confirm it's gone from `GET /banks` and RAM and disk recover. | Gone in under 3 s | Add a janitor that retries; note leaked storage |
| S9 | How does the box behave under a few visitors? | 5 parallel scripts, each: clone, 3 recalls, 2 retains. Record p50 and p95 per call and RAM. | p95 recall under 1.5 s, no errors | Lower `max_active_visitor_sandboxes`, add the warm pool, or move up a tier |
| S10 | What does one visitor session cost? | From S3, S6 and S7: tokens for 8 classifier calls plus 3 approved retains plus consolidation plus 3 adversary calls. | A number in dollars | Set `budget.per_session_usd` and `global_daily_usd` from it; if above $0.20 per session, disable visitor-bank observations or lower message limits |
| S11 | What happens when the LLM provider is unreachable? | Block the provider (bad key). Call retain, recall and clone. | Clear error responses within timeout | Make sure the adapter maps these to `MemoryLayerError`; recall must fail fast so the `all_active` fallback can take over |

## Fallback ladder for S7 (per-visitor banks)

1. **Clone works but is slow (3 to 10 s):** keep a warm pool of 5 pre-cloned banks (`hindsight.clone.warm_pool_size`), assign one on session start, refill in the background.
2. **Clone loses observations or history:** use transfer export and import instead; re-test.
3. **Neither works:** shared read-only seed bank. Visitors read from it. Their own approved changes live in Postgres only (versions, ghosts, history), and evidence for new versions comes from the message text itself. Hindsight's live updating is then shown by the owner's Slack sandbox (`/live`), not the public one. The README must say so.

## Outputs of the spike

- `spike-results.md`: every number above, the model used, the date.
- `contracts/hindsight-adapter.md`: "unverified" markers removed or kept per result.
- `contracts/config.yaml`: `candidates.mode`, `retain.extraction_mode`, `clone.*`, `budget.*`, `consolidation.*` set from measurements.
- A go or no-go on the public per-visitor bank design, recorded in `DECISIONS.md`.

## Rules for the spike

- Write throwaway scripts in `spike/`. Nothing from here ships.
- Use the seed data in `seed/seed.json` so results match the real build.
- If S1 fails to fit on the box after one tier upgrade, stop and reconsider hosting before anything else.
