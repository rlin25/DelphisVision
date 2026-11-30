"""Rate limits and the shared 429 answer (DV-072).

Contract: ``contracts/config.yaml`` ``rate_limits`` and ``sessions.new_sessions_per_ip_per_hour``,
``contracts/openapi.yaml`` (``Error``, the 429 responses).

* Per-session limits are Redis fixed windows (:func:`check_message_rate_limit`,
  :func:`check_review_rate_limit`). A refused request is uncounted again, so hammering a short
  window does not use up a longer one.
* The per-address new-session limit counts ``sessions`` rows in Postgres
  (:func:`dv_api.sandboxes.start_session`), so it survives a Redis flush; the address comes from
  :func:`dv_api.sessions.client_address`, which trusts ``X-Forwarded-For`` only from Caddy.
* Every 429 goes through :func:`too_many_requests`: the ``Error`` body, plus ``Retry-After`` (and
  ``retry_after_seconds`` in the body) whenever the wait is known.
"""

import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import redis.asyncio as aioredis
from fastapi.responses import JSONResponse

from dv_api.config import Config

# The shared client has no socket timeout (event streams block on it), so callers bound our calls.
RATE_LIMIT_TIMEOUT_SECONDS = 1.0


def error_response(
    status: int, code: str, message: str, retry_after: int | None = None
) -> JSONResponse:
    """The contract's ``Error`` body; a known wait is also sent as ``Retry-After``."""
    body: dict[str, str | int] = {"code": code, "message": message}
    headers: dict[str, str] = {}
    if retry_after is not None:
        retry_after = max(1, int(retry_after))
        body["retry_after_seconds"] = retry_after
        headers["Retry-After"] = str(retry_after)
    return JSONResponse(body, status_code=status, headers=headers)


def too_many_requests(code: str, message: str, retry_after: int | None = None) -> JSONResponse:
    return error_response(429, code, message, retry_after)


def seconds_until_next_utc_day(now: datetime | None = None) -> int:
    """When the global daily cap (counted per UTC day) resets."""
    now = now or datetime.now(UTC)
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((tomorrow - now).total_seconds()) + 1)


async def fixed_window(
    r: aioredis.Redis,
    name: str,
    subject: str,
    windows: Sequence[tuple[int, int]],
    now: float | None = None,
) -> int | None:
    """Count one action of kind ``name`` for ``subject`` in each ``(seconds, limit)`` window.

    Returns the seconds to wait if any window is over its limit (and uncounts the action), else
    None.
    """
    now = time.time() if now is None else now
    keys = [f"dv:rl:{name}:{subject}:{size}:{int(now // size)}" for size, _ in windows]
    async with r.pipeline(transaction=True) as pipe:
        for key, (size, _) in zip(keys, windows, strict=True):
            pipe.incr(key)
            pipe.expire(key, size + 5)
        results = await pipe.execute()
    counts = results[0::2]
    waits = [
        int(size - now % size) + 1
        for count, (size, limit) in zip(counts, windows, strict=True)
        if count > limit
    ]
    if not waits:
        return None
    async with r.pipeline(transaction=True) as pipe:
        for key in keys:
            pipe.decr(key)
        await pipe.execute()
    return max(waits)


async def check_message_rate_limit(
    r: aioredis.Redis, session_id: uuid.UUID, config: Config, now: float | None = None
) -> int | None:
    """``POST /messages`` (and a message retry, which costs a model call again)."""
    limits = config.rate_limits
    windows = [
        (60, limits.messages_per_session_per_minute),
        (3600, limits.messages_per_session_per_hour),
    ]
    return await fixed_window(r, "msg", str(session_id), windows, now)


async def check_review_rate_limit(
    r: aioredis.Redis, session_id: uuid.UUID, config: Config, now: float | None = None
) -> int | None:
    """``POST /reviews/{ghost_id}`` (approve or reject), per session."""
    windows = [(60, config.rate_limits.review_actions_per_session_per_minute)]
    return await fixed_window(r, "review", str(session_id), windows, now)
