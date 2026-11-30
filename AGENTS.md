# Agent brief: Delphi's Vision

You are building a two-week showpiece: a live decision observatory. A free-form chat message revises a past decision, a ghost node appears, a human approves, and a versioned graph updates live with synced panels and a provenance chain. Hindsight (Vectorize's agent memory) is the required memory layer. Read this file first, every time.

## Read order
1. `README.md` (what it is), `DECISIONS.md` (settled choices, do not reopen), `DEPLOY.md` (routing and server facts).
2. `TASKS.md`: find your issue. Its `Deps` must be done; read every file in its `Reads` column; its `Done when` is your exit test.
3. `contracts/` for anything you touch, `design/DESIGN-BRIEF.md` for anything under `web/`, `ACCEPTANCE.md` for the scripts and drills your work must satisfy.

## What is fixed (inputs, not suggestions)
- Everything in `contracts/`, `seed/`, `design/`, `DECISIONS.md`. If code and a contract disagree, the code is wrong. If you believe a contract is wrong, stop (see below).
- Postgres drives the live graph. Hindsight fills evidence and finds candidates behind it. Never let the graph wait on Hindsight.
- Public URL layout: the app lives only under `/delphisvision` (Next.js `basePath`, API under `/delphisvision/api`, cookie `Path=/delphisvision`). No subdomain.

## How to work
- One issue per branch and PR, under about 400 changed lines, tests included. PR title starts with the issue ID (`DV-041: ...`). Link the `Done when` line and say how you met it.
- Modules never import each other's internals. Cross boundaries only through the `MemoryLayer` protocol, the API, the event envelope, or Celery task signatures.
- Integration tests use real Postgres and Redis. Hindsight is faked at the `MemoryLayer` protocol except in the nightly job. Anything that would spend model tokens in a test uses recorded fixtures.
- Seed date tokens render relative to the load date. Tests and goldens pin `SEED_CLOCK=2026-12-02`.
- Anything under `web/` ships with a screenshot (1440 and 1024 wide) in the PR. Use only the variables in `design/tokens.css`; no raw colors or pixel values in components.
- Keep line endings LF. Python 3.12, type hints, and the repo's formatter and linter settings once DV-012 lands them.

## Hard limits
- Never read, print, log, commit or paste secrets. API keys and tokens come from environment variables only. `.env` files are never committed.
- Do not touch the production server or deploy to it. DV-080 is the only deployment issue and the owner runs it. All development and tests run elsewhere.
- Do not change a contract in the same PR as code that depends on it. Contract changes are their own PR, update the drift tests, and are labeled `contract-change`.
- Do not start Epics 6 to 9 before the day-5 checkpoint (DV-052) passes, unless the issue is marked parallel.
- Never cut DV-050, DV-052, DV-041, DV-023 or DV-044. The cut order is in `SCHEDULE.md`.

## Parallel sessions
- Several agent sessions run at once on one machine. Never run `make up` and never publish host ports. If you need Postgres, use a uniquely named Compose project with no published ports.
- Finish by pushing your branch and opening the PR. Never merge it.
- If a tool or permission prompt blocks you, stop and report the block. Do not work around it.
- Web PRs that change visuals need the 1440 and 1024 screenshots once `make shots` exists. Until then the owner decides per PR.

## When to stop and ask (open an issue labeled `needs-owner`, do not improvise)
- A contract, the schema, or `DECISIONS.md` contradicts itself or the code you need.
- Hindsight behaves differently from `contracts/hindsight-adapter.md`.
- An issue's `Done when` cannot be met as written.
- You would need a new dependency, service, secret, or model provider.
Write what you found, what you expected, and the smallest change that would unblock you.

## Definition of done
Tests pass in CI, drift tests pass, the `Done when` line is demonstrably met, no new warnings, and the PR description says what changed and what was not done.
