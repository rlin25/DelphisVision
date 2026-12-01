COMPOSE   := docker compose
# Tagged by dependency content so parallel checkouts with different deps never share an image.
DEV_IMAGE := delphisvision-dev:$(shell cat api/pyproject.toml api/Dockerfile | sha256sum | cut -c1-12)
DEV_RUN   := docker run --rm -v "$(CURDIR)":/repo -w /repo $(DEV_IMAGE)

.PHONY: up down logs ps test lint fmt dev-image loadtest reset-live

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
