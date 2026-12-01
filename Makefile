COMPOSE   := docker compose
# Tagged by dependency content so parallel checkouts with different deps never share an image.
DEV_IMAGE := delphisvision-dev:$(shell cat api/pyproject.toml api/Dockerfile | sha256sum | cut -c1-12)
DEV_RUN   := docker run --rm -v "$(CURDIR)":/repo -w /repo $(DEV_IMAGE)

.PHONY: up down logs ps test lint fmt dev-image loadtest reset-live demo-local demo-record \
        prod-config prod-build prod-up prod-down prod-ps prod-logs prod-migrate prod-seed prod-seed-bank \
        prod-reset-live prod-backup prod-backups prod-restore prod-caddy-validate prod-caddy-reload

## Start Postgres, Redis, the API stub and the web stub; wait until all are healthy.
up: .env
	$(COMPOSE) up -d --build --wait

down:
	$(COMPOSE) down

logs:
	$(COMPOSE) logs -f

ps:
	$(COMPOSE) ps

## Local-only secrets file. Generated once with a random Postgres password; never committed.
.env:
	@umask 077; printf 'POSTGRES_PASSWORD=%s\n' "$$(openssl rand -hex 24)" > .env
	@echo "Created .env with a generated local Postgres password."

## Restore the Slack owner sandbox (/live) to the seed state: rows, Hindsight bank and event stream.
## Runs inside the running api container (needs the seed loaded and the dv-seed bank built).
reset-live:
	$(COMPOSE) exec -T api python -m dv_api.reset_live

dev-image:
	docker build -q --target dev -t $(DEV_IMAGE) api > /dev/null

## Tests run against a throwaway Postgres and Redis in a uniquely named Compose project with no published
## ports, so parallel runs on one machine never collide. The project is torn down afterward.
test: dev-image
	@set -e; project="dvtest-$$(od -An -N6 -tx1 /dev/urandom | tr -d ' \n')"; \
	trap "$(COMPOSE) -p $$project -f compose.test.yaml down -v >/dev/null 2>&1" EXIT; \
	$(COMPOSE) -p "$$project" -f compose.test.yaml up -d --wait >/dev/null 2>&1; \
	docker run --rm --network "$${project}_default" \
	  -e DATABASE_URL=postgresql://dvtest@postgres:5432/dvtest \
	  -e REDIS_URL=redis://redis:6379/0 \
	  -v "$(CURDIR)":/repo -w /repo $(DEV_IMAGE) pytest

lint: dev-image
	$(DEV_RUN) sh -c "ruff check . && ruff format --check ."

fmt: dev-image
	$(DEV_RUN) sh -c "ruff check --fix . && ruff format ."

## Load test (DV-026, SPIKE.md S9): N simultaneous visitors against a running API, Markdown report.
## Standard library only, so it runs with any python3. Example for the baseline run:
##   make loadtest LOADTEST_URL=https://<host>/delphisvision/api LOADTEST_ARGS="--docker --docker-host ssh://<user>@<host>"
LOADTEST_URL      ?= http://127.0.0.1:8000/delphisvision/api
LOADTEST_VISITORS ?= 5
LOADTEST_OUT      ?= loadtest-report.md
LOADTEST_ARGS     ?=
loadtest:
	@python3 tools/loadtest.py --base-url "$(LOADTEST_URL)" --visitors $(LOADTEST_VISITORS) \
	  --out "$(LOADTEST_OUT)" $(LOADTEST_ARGS); status=$$?; cat "$(LOADTEST_OUT)"; exit $$status

## ---------------------------------------------------------------------------------------------
## Production (DV-080). Run on the server only, from the repo checkout, with a filled-in .env.
## Step-by-step first deploy, restore and reboot test: deploy/RUNBOOK.md.
PROD := $(COMPOSE) -f compose.yaml -f compose.prod.yaml

## Render the merged production config (fails if a required .env value is missing).
prod-config:
	$(PROD) config --quiet && echo "compose.prod.yaml: config OK"

prod-build:
	$(PROD) build --pull

## Build, start everything and wait until every service with a healthcheck is healthy.
prod-up:
	@test -f .env || { echo "No .env: copy .env.example to .env and fill it in (deploy/RUNBOOK.md)."; exit 1; }
	$(PROD) up -d --build --wait --remove-orphans

prod-down:
	$(PROD) down

prod-ps:
	$(PROD) ps

## Follow logs; narrow with SERVICE=api (or worker, caddy, pg-backup, ...).
SERVICE ?=
prod-logs:
	$(PROD) logs -f --tail=200 $(SERVICE)

prod-migrate:
	$(PROD) run --rm --no-deps api python -m dv_api.db.migrate

## Load seed/seed.json into Postgres (idempotent; migrates first).
prod-seed:
	$(PROD) run --rm --no-deps api python -m dv_api.seed

## Build the dv-seed Hindsight bank from the seed (spends Hindsight LLM tokens once).
prod-seed-bank:
	$(PROD) run --rm --no-deps api python -m dv_api.seed_bank

prod-reset-live:
	$(PROD) exec -T api python -m dv_api.reset_live

## Take one Postgres dump now (same script and rotation as the daily run) and list the backups.
prod-backup:
	$(PROD) exec -T pg-backup /bin/sh /usr/local/bin/pg-backup.sh once
	@$(MAKE) --no-print-directory prod-backups

prod-backups:
	$(PROD) exec -T pg-backup sh -c 'ls -lh /backups'

## Restore a dump over the live database: make prod-restore DUMP=delphisvision-<stamp>.dump
## Stops the app processes first so nothing writes during the restore, then starts them again.
DUMP ?=
prod-restore:
	@test -n "$(DUMP)" || { echo "Usage: make prod-restore DUMP=delphisvision-<stamp>.dump (see make prod-backups)"; exit 1; }
	$(PROD) stop api worker outbox warm-pool sandbox-sweep
	$(PROD) exec -T pg-backup pg_restore --clean --if-exists --no-owner --single-transaction -d delphisvision "/backups/$(DUMP)"
	$(PROD) up -d --wait

prod-caddy-validate:
	$(PROD) exec -T caddy caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile

## Apply Caddyfile edits without dropping connections.
prod-caddy-reload:
	$(PROD) exec -T caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile

## Local checkpoint demo (DV-052): the real API, an in-process worker and the Next.js app on one loopback
## port, with a recorded classifier, the in-memory MemoryLayer and a fake Slack Web API. No model is called
## and no secret is read. Needs a local Postgres (a role that may create databases) and Redis, e.g.:
##   make demo-local DEMO_DATABASE_URL=postgresql://dvtest@127.0.0.1:5432/dvtest DEMO_REDIS_URL=redis://127.0.0.1:6379/11
## Then, in a second shell, `make demo-record` saves docs/checkpoint/*.webm. See docs/checkpoint/README.md.
DEMO_PYTHON       ?= python3
DEMO_DATABASE_URL ?= $(DATABASE_URL)
DEMO_REDIS_URL    ?= $(REDIS_URL)
demo-local:
	DV_DEMO=1 DATABASE_URL="$(DEMO_DATABASE_URL)" REDIS_URL="$(DEMO_REDIS_URL)" $(DEMO_PYTHON) tools/demo/serve.py

demo-record:
	node tools/demo/record.mjs docs/checkpoint
