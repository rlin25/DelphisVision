"""Delphi's Vision API.

Every route is served under BASE_PATH so the same URLs work behind Caddy
(which forwards /delphisvision/api/* unchanged) and when the container is hit
directly. Contract routes from contracts/openapi.yaml mount at BASE_PATH + "/v1".

Startup loads and validates the runtime config (DV-020); a bad config stops the process
with a message naming every bad key before any request is served.
"""

import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI

from dv_api import (
    events,
    health,
    messages,
    outbox,
    reads,
    review,
    reviews,
    sessions,
    slack,
    slack_interactivity,
)
from dv_api.config import ConfigError, config_path, load_config
from dv_api.enqueue import enqueue_process_message
from dv_api.memory import memory_from_config

BASE_PATH = "/delphisvision/api"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    try:
        config = load_config()
        if config.app.api_base_path != BASE_PATH:
            raise ConfigError(
                str(config_path()),
                [f"app.api_base_path must be {BASE_PATH!r}, the path this API is served under"],
            )
        prompts = sessions.load_suggested_prompts(config)
    except ConfigError as exc:
        # Printed first so the reason leads the output, ahead of the server's traceback.
        print(f"Startup aborted. {exc}", file=sys.stderr, flush=True)
        raise
    app.state.config = config
    app.state.suggested_prompts = prompts
    app.state.memory = memory_from_config(config.hindsight)  # connects per call
    app.state.enqueue_message = enqueue_process_message  # DV-033: Celery dv.process_message
    # The client connects on first use; without REDIS_URL the event stream answers 503.
    app.state.redis = events.redis_client() if os.environ.get("REDIS_URL") else None
    # Reviews publish their events right after commit (the outbox sweeper is the fallback).
    app.state.publisher = outbox.redis_client() if os.environ.get("REDIS_URL") else None
    app.state.enqueue_retain = review.enqueue_retain_version  # Celery dv.retain_version
    app.state.enqueue_prompt_sync = review.enqueue_slack_prompt_sync  # dv.slack_sync_prompt
    try:
        yield
    finally:
        if app.state.redis is not None:
            await app.state.redis.aclose()
        if app.state.publisher is not None:
            app.state.publisher.close()


app = FastAPI(
    title="Delphi's Vision API",
    docs_url=f"{BASE_PATH}/docs",
    openapi_url=f"{BASE_PATH}/openapi.json",
    redoc_url=None,
    lifespan=lifespan,
)

router = APIRouter(prefix=BASE_PATH)


@router.get("/healthz")
def healthz() -> dict[str, str]:
    """Process liveness for Compose healthchecks. Not the contract's /v1/health panel."""
    return {"status": "ok"}


app.include_router(router)
app.include_router(events.router, prefix=f"{BASE_PATH}/v1")
for module in (sessions, messages, reviews, reads, health, slack, slack_interactivity):
    app.include_router(module.router, prefix=f"{BASE_PATH}/v1")
