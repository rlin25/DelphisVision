"""``GET /v1/health``: health panel data (DV-025; DV-075 adds the rest).

Contract: ``contracts/openapi.yaml`` (``Health``). Every field is optional, and a field is sent only
when something measures it today:

* ``demo_state``: ``live`` when Postgres and Redis both answer and the synthetic check
  (DV-076, :mod:`dv_api.synthetic`) has not failed ``monitoring.failures_before_resting`` times
  in a row, else ``resting``.
* ``last_synthetic_check`` and ``last_synthetic_ok`` (DV-076): when the last synthetic check ran and
  whether it passed; left out before the first run or when Redis does not answer.
* ``queue_depth``: messages waiting for a worker (``messages.status = 'queued'``), all sandboxes.
* ``p95_latency_ms``: 95th percentile of ``processed_at - created_at`` over messages processed in
  the last hour; left out when there are none.
* ``reconciliation_flags``: evidence rows whose reconciliation with Postgres failed
  (``decision_evidence.reconciled = false``).
* ``memory_layer``: ``MemoryLayer.ready()``. ``slow`` when it answers after
  ``classifier.candidates.recall_timeout_seconds`` (recall would have fallen back by then) or not
  within ``PROBE_TIMEOUT_SECONDS``; ``down`` when it says it is not ready.
* ``model_provider`` (DV-075): from the outcome of the last ``MODEL_RECENT_CALLS`` model calls
  (``usage_ledger`` rows of kind ``classify`` or ``adversary``) in the last
  ``MODEL_WINDOW_MINUTES``. A call that produced no reply leaves a zero-token row. ``down`` when
  the latest call failed, ``slow`` instead when its dead letter says ``timeout``; ``slow`` when the
  latest call answered but an earlier one in the window failed; else ``ok``. Left out when no model
  call was made in the window.
* ``hindsight_calls`` and ``recall_p95_ms`` (DV-075): memory layer calls and recall latency over
  the last hour, recorded in Redis by every process (``dv_api.memory.metrics``); left out when
  Redis does not answer, and ``recall_p95_ms`` also when nothing was recalled.
* ``slack``: ``disabled`` when ``slack.enabled`` is false; ``degraded`` when a review prompt post or
  update failed in the last ten minutes (``dv_api.slack_prompts``, "Slack prompt failed"); left out
  otherwise.

The endpoint always answers 200: it reports the outage rather than being one.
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
from dv_api.memory.metrics import read_metrics
from dv_api.slack_prompts import FAILURE_FLAG_KEY as SLACK_PROMPT_FAILED_KEY
from dv_api.synthetic import SyntheticState, read_state_async

log = logging.getLogger(__name__)

PROBE_TIMEOUT_SECONDS = 3.0
MODEL_WINDOW_MINUTES = 15
MODEL_RECENT_CALLS = 10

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
    hindsight_calls: int = None  # type: ignore[assignment]
    recall_p95_ms: int = None  # type: ignore[assignment]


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
            provider = model_provider_level(conn)
    except (psycopg.Error, RuntimeError):
        log.warning("health: Postgres is unreachable", exc_info=True)
        return None
    assert row is not None
    queued, p95_seconds, flags = row
    out: dict[str, Any] = {"queue_depth": int(queued), "reconciliation_flags": int(flags)}
    if p95_seconds is not None:
        out["p95_latency_ms"] = round(float(p95_seconds) * 1000)
    if provider is not None:
        out["model_provider"] = provider
    return out


def model_provider_level(conn: psycopg.Connection) -> Level | None:
    """The model provider's state from recent call outcomes, or None without recent calls."""
    rows = conn.execute(
        "SELECT tokens_in = 0 AND tokens_out = 0, message_id FROM usage_ledger"
        " WHERE kind IN ('classify', 'adversary')"
        " AND created_at > now() - make_interval(mins => %s)"
        " ORDER BY created_at DESC, id DESC LIMIT %s",
        (MODEL_WINDOW_MINUTES, MODEL_RECENT_CALLS),
    ).fetchall()
    if not rows:
        return None
    latest_failed, message_id = rows[0]
    if not latest_failed:
        return "slow" if any(failed for failed, _ in rows) else "ok"
    timed_out = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM dead_letters WHERE message_id = %s"
        " AND error LIKE 'ModelCallError: timeout%%')",
        (message_id,),
    ).fetchone()
    return "slow" if timed_out and timed_out[0] else "down"


async def redis_ok(r: aioredis.Redis | None) -> bool:
    if r is None:
        return False
    try:
        async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
            return bool(await r.ping())
    except (redis.RedisError, OSError, TimeoutError):
        log.warning("health: Redis is unreachable", exc_info=True)
        return False


async def memory_metrics(r: aioredis.Redis | None) -> dict[str, int]:
    if r is None:
        return {}
    try:
        async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
            return await read_metrics(r)
    except (redis.RedisError, OSError, TimeoutError, ValueError):
        log.warning("health: memory layer metrics are unreadable", exc_info=True)
        return {}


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
    r = getattr(state, "redis", None)
    database, redis_up, memory, metrics, synthetic = await asyncio.gather(
        run_in_threadpool(database_health),
        redis_ok(r),
        memory_level(state.memory, config.classifier.candidates.recall_timeout_seconds),
        memory_metrics(r),
        synthetic_state(r),
    )
    resting = synthetic is not None and synthetic.resting(config.monitoring)
    health = Health(
        demo_state="live" if database is not None and redis_up and not resting else "resting",
        memory_layer=memory,
        **(database or {}),
        **metrics,
    )
    if synthetic is not None:
        health.last_synthetic_check = synthetic.checked_at
        health.last_synthetic_ok = synthetic.ok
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


async def synthetic_state(r: aioredis.Redis | None) -> SyntheticState | None:
    """The last synthetic check (DV-076), or None before the first one or without Redis."""
    if r is None:
        return None
    try:
        async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
            return await read_state_async(r)
    except (redis.RedisError, OSError, TimeoutError):
        return None


async def demo_resting(r: aioredis.Redis | None, config: Config) -> bool:
    """True while the synthetic check says the demo is resting."""
    state = await synthetic_state(r)
    return state is not None and state.resting(config.monitoring)
