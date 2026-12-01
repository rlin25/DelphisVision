"""``GET /v1/health``: health panel data (DV-025; DV-075 adds the rest).

Contract: ``contracts/openapi.yaml`` (``Health``). Every field is optional, and a field is sent only
when something measures it today:

* ``demo_state``: ``live`` when Postgres and Redis both answer, else ``resting``.
* ``queue_depth``: messages waiting for a worker (``messages.status = 'queued'``), all sandboxes.
* ``p95_latency_ms``: 95th percentile of ``processed_at - created_at`` over messages processed in
  the last hour; left out when there are none.
* ``reconciliation_flags``: evidence rows whose reconciliation with Postgres failed
  (``decision_evidence.reconciled = false``).
* ``memory_layer``: ``MemoryLayer.ready()``. ``slow`` when it answers after
  ``classifier.candidates.recall_timeout_seconds`` (recall would have fallen back by then) or not
  within ``PROBE_TIMEOUT_SECONDS``; ``down`` when it says it is not ready.
* ``slack``: ``disabled`` when ``slack.enabled`` is false; ``degraded`` when a review prompt post or
  update failed in the last ten minutes (``dv_api.slack_prompts``, "Slack prompt failed"); left out
  otherwise.

``model_provider`` and ``last_synthetic_*`` have no source yet and are left out. The endpoint always
answers 200: it reports the outage rather than being one.
"""

import asyncio
import logging
import time
from datetime import datetime
from typing import Any, Literal

import psycopg
import redis
import redis.asyncio as aioredis
from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from dv_api.config import Config
from dv_api.db import connect
from dv_api.memory import MemoryLayer
from dv_api.slack_prompts import FAILURE_FLAG_KEY as SLACK_PROMPT_FAILED_KEY

log = logging.getLogger(__name__)

PROBE_TIMEOUT_SECONDS = 3.0

router = APIRouter()

Level = Literal["ok", "slow", "down"]


class Health(BaseModel):
    # All optional and none nullable in the contract: serve with response_model_exclude_none.
    queue_depth: int = None  # type: ignore[assignment]
    p95_latency_ms: int = None  # type: ignore[assignment]
    memory_layer: Level = None  # type: ignore[assignment]
    model_provider: Level = None  # type: ignore[assignment]
    slack: Literal["ok", "degraded", "disabled"] = None  # type: ignore[assignment]
    demo_state: Literal["live", "resting"] = None  # type: ignore[assignment]
    reconciliation_flags: int = None  # type: ignore[assignment]
    last_synthetic_check: datetime = None  # type: ignore[assignment]
    last_synthetic_ok: bool = None  # type: ignore[assignment]


def database_health() -> dict[str, Any] | None:
    """Queue depth, p95 latency and reconciliation flags, or None if Postgres does not answer."""
    try:
        with connect(autocommit=True, connect_timeout=int(PROBE_TIMEOUT_SECONDS)) as conn:
            row = conn.execute(
                "SELECT (SELECT count(*) FROM messages WHERE status = 'queued'),"
                " (SELECT percentile_cont(0.95) WITHIN GROUP"
                "   (ORDER BY extract(epoch FROM processed_at - created_at))"
                "   FROM messages WHERE status = 'processed'"
                "   AND processed_at > now() - interval '1 hour'),"
                " (SELECT count(*) FROM decision_evidence WHERE reconciled = false)"
            ).fetchone()
    except (psycopg.Error, RuntimeError):
        log.warning("health: Postgres is unreachable", exc_info=True)
        return None
    assert row is not None
    queued, p95_seconds, flags = row
    out: dict[str, Any] = {"queue_depth": int(queued), "reconciliation_flags": int(flags)}
    if p95_seconds is not None:
        out["p95_latency_ms"] = round(float(p95_seconds) * 1000)
    return out


async def redis_ok(r: aioredis.Redis | None) -> bool:
    if r is None:
        return False
    try:
        async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
            return bool(await r.ping())
    except (redis.RedisError, OSError, TimeoutError):
        log.warning("health: Redis is unreachable", exc_info=True)
        return False


async def memory_level(memory: MemoryLayer, slow_after_seconds: float) -> Level:
    started = time.monotonic()
    try:
        async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
            ready = await run_in_threadpool(memory.ready)
    except TimeoutError:
        return "slow"
    except Exception:  # an adapter bug must not take the health panel down with it
        log.warning("health: memory layer probe failed", exc_info=True)
        return "down"
    if not ready:
        return "down"
    return "slow" if time.monotonic() - started > slow_after_seconds else "ok"


@router.get("/health", response_model=Health, response_model_exclude_none=True)
async def get_health(request: Request) -> Health:
    state = request.app.state
    config: Config = state.config
    database, redis_up, memory = await asyncio.gather(
        run_in_threadpool(database_health),
        redis_ok(getattr(state, "redis", None)),
        memory_level(state.memory, config.classifier.candidates.recall_timeout_seconds),
    )
    health = Health(
        demo_state="live" if database is not None and redis_up else "resting",
        memory_layer=memory,
        **(database or {}),
    )
    if not config.slack.enabled:
        health.slack = "disabled"
    elif redis_up and await slack_prompt_failed(getattr(state, "redis", None)):
        health.slack = "degraded"
    return health


async def slack_prompt_failed(r: aioredis.Redis | None) -> bool:
    if r is None:
        return False
    try:
        async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
            return bool(await r.exists(SLACK_PROMPT_FAILED_KEY))
    except (redis.RedisError, OSError, TimeoutError):
        return False
