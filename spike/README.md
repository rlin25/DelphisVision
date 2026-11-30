# Spike harness

Runs experiments S0 to S11 from `../SPIKE.md` against a live Hindsight server and writes `../spike-results.md`. Standard library only (Python 3.9+), no installs.

## Run it

```bash
# 1. Start Hindsight on the box (from the project's quick start; use the provider you chose in DV-003)
docker run -d --name hindsight -p 8888:8888 -p 9999:9999 \
  -e HINDSIGHT_API_LLM_PROVIDER=openai \
  -e HINDSIGHT_API_LLM_API_KEY=$OPENAI_API_KEY \
  -v $HOME/.hindsight-docker:/home/hindsight/.pg0 \
  ghcr.io/vectorize-io/hindsight:latest
# (The model variable is not covered here. Check the Hindsight configuration docs and write the model down for the report.)

# 2. Run everything (about 5 to 15 minutes, mostly waiting on consolidation)
export HINDSIGHT_URL=http://localhost:8888
export PRICE_IN_PER_MTOK=0.25 PRICE_OUT_PER_MTOK=2.00     # your model's prices, in dollars per million tokens
python3 spike/run_spike.py

# 3. Read the result
cat spike-results.md
```

Run it **on the Contabo box**, or on a machine that can reach it, so S1 and S9 measure the real hardware. If the box has Docker, S1 and S9 also record Hindsight's container RAM.

## Options

| What | How |
|---|---|
| One or two steps | `python3 spike/run_spike.py s05 s07` (steps: s00 s01 s02 s04 s05 s06 s07 s08 s09 s10; s02 covers S2 and S3) |
| Outage drill (S11) | Run the full spike first with `--keep`. Restart Hindsight with an invalid LLM key. Run `SPIKE_RUN=<run id printed at start> python3 spike/run_spike.py --phase s11`. Restore the key |
| Keep the spike banks | `--keep`. Banks are named `spike-<run id>-...` and deleted at the end otherwise |
| Other extraction mode | `SPIKE_MODE=concise python3 spike/run_spike.py` (the seed bank for S5 to S7 is built in this mode; default `verbatim`) |
| API key | `HINDSIGHT_API_KEY=...` sent as a bearer token |
| Slow box | `SPIKE_CONSOL_WAIT=300` (seconds to wait for consolidation, default 120) |

## What each step does

| Step | Does | Records |
|---|---|---|
| s00 | Downloads the server's own OpenAPI and extracts the request and response shapes for the endpoints in `contracts/hindsight-adapter.md` | `out/server-openapi.json`, `out/schemas.json` |
| s01 | Waits for `/health/ready`, reads container RAM | readiness, idle RAM |
| s02 | Creates banks in `verbatim` and `concise` mode, reads config back, retains 5 seed statements in each, counts LLM calls and tokens per retain from `llm-requests/stats` | S2 and S3 |
| s04 | Retains items carrying `metadata`, `tags`, `document_id`, `context`, then checks which come back from recall | which field can carry a decision ID |
| s05 | Builds the seed bank from `seed/seed.json` (all 32 versions, oldest first), waits for consolidation, runs the 13 revision cases through recall as `observation`, `world` and both | hits in top 3, latency |
| s06 | Retains 6 revisions of D-004 (3 left to consolidate on their own, 3 with `POST /consolidate`), times each until `consolidated_at` is set, saves the observation history before and after | consolidation seconds, history contents |
| s07 | Clones the seed bank, checks LLM calls during the clone, same recall, history works in the clone, and a write in the clone does not leak back | clone verdict |
| s08 | Deletes the clone, checks it is gone | delete time |
| s09 | 5 simultaneous visitors: clone, 3 recalls, 2 retains, delete | p50 and p95 per operation, peak RAM |
| s10 | Measures tokens for one approved change (retain plus consolidation), turns them into dollars with the price variables, adds assumed classifier and adversary costs | suggested budget numbers |
| s11 | With a broken LLM key: retain, recall, clone | status codes and times |

## When a step fails

The harness guesses request shapes where Hindsight's are unverified. If a step reports a failure that looks like a shape problem (HTTP 400 or 422):

1. Open `out/schemas.json` (from s00) for the real shape and `out/calls.jsonl` for the exact request that failed and the server's error.
2. Fix the body in `common.py` (`create_bank`, `retain`, `recall`) or `steps.py` (`do_clone`).
3. Rerun only that step.

Likeliest shape surprises: the body of `PUT /banks/{id}`, whether clone parameters belong in the query or the body (the harness tries both), the field that holds the retained memory ID in the retain response, and how recall nests its results (the harness takes the first list of objects it finds).

Judge S5 and S7 by the raw evidence as well as the verdict. `out/results.json` holds every per-case result.

## The mock

`mock_hindsight.py` is a stand-in server that implements these endpoints with my assumptions about their shapes. It exists to test the scripts, nothing else.

```bash
python3 spike/mock_hindsight.py 18888 &
HINDSIGHT_URL=http://127.0.0.1:18888 SPIKE_OUT=/tmp/mock-out SPIKE_REPORT=/tmp/mock-report.md SPIKE_POLL_S=0.2 python3 spike/run_spike.py
```

Always point `SPIKE_OUT` and `SPIKE_REPORT` somewhere else when using the mock, so mock numbers never land in `spike-results.md`. Failure modes: `MOCK_CLONE=fail`, `MOCK_CLONE=slow`, `MOCK_BROKEN_LLM=1`. A passing mock run proves the harness works. It says nothing about Hindsight.

## Outputs

- `../spike-results.md`: verdict table and a block of recommended values for `contracts/config.yaml`
- `out/results.json`: every measured value
- `out/calls.jsonl`: every HTTP call with timing, request and response (truncated)
- `out/schemas.json`, `out/server-openapi.json`: the real API shapes
- `out/history-before.json`, `out/history-after.json`: observation history around the D-004 revisions
