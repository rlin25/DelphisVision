COMPOSE   := docker compose
DEV_IMAGE := delphisvision-dev
DEV_RUN   := docker run --rm -v "$(CURDIR)":/repo -w /repo $(DEV_IMAGE)

.PHONY: up down logs ps test lint fmt dev-image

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

dev-image:
	docker build -q --target dev -t $(DEV_IMAGE) api > /dev/null

test: dev-image
	$(DEV_RUN) pytest

lint: dev-image
	$(DEV_RUN) sh -c "ruff check . && ruff format --check ."

fmt: dev-image
	$(DEV_RUN) sh -c "ruff check --fix . && ruff format ."
