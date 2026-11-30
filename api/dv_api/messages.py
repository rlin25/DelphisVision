"""``POST /v1/messages``: ingest a chat message and queue it for the worker (DV-022).

Contract: ``contracts/ghost-state-machine.md`` section 1 steps 1 to 5, ``contracts/openapi.yaml``
(``/messages``), ``contracts/config.yaml`` (``classifier.max_message_chars``, ``rate_limits``,
``budget``).

1. ``origin = system`` is Delphi's own output coming back: 204, nothing stored.
2. Text over ``classifier.max_message_chars``: 413, nothing stored, no model call.
3. Per-session rate limits (Redis fixed windows) and the budget: 429.
4. Insert the row ``queued``; a repeated ``transaction_id`` (or Slack ``ts``) returns the stored
   message with 200 and is not queued again.
5. After the insert commits, hand the message ID to the enqueuer (:mod:`dv_api.enqueue`).

:func:`insert_message` holds steps 4 and the sandbox touch, so the Slack adapter (DV-044) can reuse
it for the owner sandbox, which has no cookie.
"""

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Literal

import psycopg
import redis
import redis.asyncio as aioredis
from fastapi import APIRouter, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from dv_api.config import Config
from dv_api.db import connect
from dv_api.enqueue import Enqueuer, enqueue_process_message
from dv_api.usage import read_usage, seconds_until_utc_midnight

log = logging.getLogger(__name__)

# The shared client has no socket timeout (event streams block on it), so bound our calls here.
RATE_LIMIT_TIMEOUT_SECONDS = 1.0

router = APIRouter()


class MessageIn(BaseModel):
    source: Literal["slack", "sim"]
    channel_id: str | None = None
    author_id: str
    # The cap is enforced by hand so an oversize message answers 413, not a validation error.
    text: str = Field(min_length=1)
    transaction_id: uuid.UUID
    origin: Literal["external", "system"]
    slack_ts: str | None = None


class MessageAccepted(BaseModel):
    message_id: uuid.UUID
    status: Literal["queued", "processing", "processed", "failed", "dropped"]


@dataclass(frozen=True)
class Ingested:
    message: MessageAccepted
    created: bool  # False when the transaction_id (or slack_ts) was already stored


def insert_message(
    conn: psycopg.Connection, sandbox_id: uuid.UUID, msg: MessageIn, idle_ttl_seconds: int
) -> Ingested:
    """Store the message ``queued``, or return the one already stored for its transaction_id.

    A new message also counts as sandbox activity (section 8) and pushes its expiry out.
    Commits before returning, so the worker can see the row as soon as it is enqueued.
    """
    with conn.transaction():
        row = conn.execute(
            "INSERT INTO messages"
            " (sandbox_id, source, channel_id, author_id, text, origin, transaction_id, slack_ts)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT DO NOTHING RETURNING message_id, status::text",
            (
                sandbox_id,
                msg.source,
                msg.channel_id,
                msg.author_id,
                msg.text,
                msg.origin,
                msg.transaction_id,
                msg.slack_ts,
            ),
        ).fetchone()
        if row is not None:
            conn.execute(
                "UPDATE sandboxes SET last_active_at = now(),"
                " expires_at = CASE WHEN expires_at IS NULL THEN NULL"
                "  ELSE now() + %s * interval '1 second' END"
                " WHERE sandbox_id = %s",
                (idle_ttl_seconds, sandbox_id),
            )
            return Ingested(MessageAccepted(message_id=row[0], status=row[1]), created=True)
        existing = conn.execute(
            "SELECT message_id, status::text FROM messages WHERE sandbox_id = %s"
            " AND (transaction_id = %s OR (slack_ts IS NOT NULL AND slack_ts = %s))"
            " ORDER BY created_at LIMIT 1",
            (sandbox_id, msg.transaction_id, msg.slack_ts),
        ).fetchone()
    if existing is None:  # the conflicting row was deleted in between; vanishingly rare
        raise RuntimeError("message conflict without a stored row")
    return Ingested(MessageAccepted(message_id=existing[0], status=existing[1]), created=False)


@dataclass(frozen=True)
class _Visitor:
    session_id: uuid.UUID
    sandbox_id: uuid.UUID


def _visitor(cookie: str | None) -> _Visitor | None:
    try:
        session_id = uuid.UUID(cookie or "")
    except ValueError:
        return None
    with connect(autocommit=True) as conn:
        row = conn.execute(
            "UPDATE sessions s SET last_seen_at = now() FROM sandboxes b"
            " WHERE s.session_id = %s AND b.sandbox_id = s.sandbox_id AND b.kind = 'visitor'"
            " AND b.state = 'ready' AND b.expires_at > now()"
            " RETURNING s.sandbox_id",
            (session_id,),
        ).fetchone()
    return _Visitor(session_id, row[0]) if row else None


def _budget_refusal(session_id: uuid.UUID, config: Config) -> JSONResponse | None:
    """429 ``at_capacity`` when the global daily cap or the session's budget is reached.

    Both read as the friendly "demo is at capacity" (ghost-state-machine.md section 1 step 3,
    ACCEPTANCE.md Script A step 8). Only new messages are refused; viewing and reviewing go on.
    """
    with connect(autocommit=True) as conn:
        usage = read_usage(conn, session_id, config.budget)
    if usage.global_state == "at_capacity":
        return _error(
            429,
            "at_capacity",
            "The demo is at capacity for today. You can still explore the graph and review"
            " pending changes; new messages open again tomorrow.",
            seconds_until_utc_midnight(),
        )
    if usage.state == "at_capacity":
        return _error(
            429,
            "at_capacity",
            "The demo is at capacity for this session. You can still explore the graph and"
            " review pending changes.",
        )
    return None


def _store(sandbox_id: uuid.UUID, msg: MessageIn, ttl: int) -> Ingested:
    with connect(autocommit=True) as conn:
        return insert_message(conn, sandbox_id, msg, ttl)


async def check_rate_limit(
    r: aioredis.Redis, session_id: uuid.UUID, config: Config, now: float | None = None
) -> int | None:
    """Count one message for the session. Returns seconds to wait if a limit is exceeded.

    Fixed windows per minute and per hour. A refused message is uncounted again, so hammering the
    minute limit does not use up the hour.
    """
    limits = config.rate_limits
    now = time.time() if now is None else now
    windows = [
        (60, limits.messages_per_session_per_minute),
        (3600, limits.messages_per_session_per_hour),
    ]
    keys = [f"dv:rl:msg:{session_id}:{size}:{int(now // size)}" for size, _ in windows]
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


def _error(status: int, code: str, message: str, retry_after: int | None = None) -> JSONResponse:
    body: dict[str, str | int] = {"code": code, "message": message}
    if retry_after is not None:
        body["retry_after_seconds"] = retry_after
    return JSONResponse(body, status_code=status)


@router.post(
    "/messages",
    status_code=202,
    response_model=MessageAccepted,
    responses={
        200: {"model": MessageAccepted, "description": "Duplicate transaction_id"},
        204: {"description": "Dropped because origin is system"},
    },
)
async def post_message(
    msg: MessageIn, request: Request, response: Response
) -> MessageAccepted | Response:
    state = request.app.state
    config: Config = state.config

    if msg.origin == "system":
        return Response(status_code=204)
    if len(msg.text) > config.classifier.max_message_chars:
        limit = config.classifier.max_message_chars
        return _error(413, "too_long", f"Messages are limited to {limit} characters.")

    visitor = await run_in_threadpool(_visitor, request.cookies.get(config.sessions.cookie_name))
    if visitor is None:
        return _error(404, "not_found", "No active session. Start one with POST /session.")

    r: aioredis.Redis | None = state.redis
    if r is not None:
        try:
            async with asyncio.timeout(RATE_LIMIT_TIMEOUT_SECONDS):
                wait = await check_rate_limit(r, visitor.session_id, config)
        except (redis.RedisError, TimeoutError):
            # The budget below still caps spend, so a Redis outage does not stop the demo.
            log.warning("messages: rate limiter unavailable, allowing the message")
            wait = None
        if wait is not None:
            return _error(429, "rate_limited", "Slow down a little.", wait)

    refusal = await run_in_threadpool(_budget_refusal, visitor.session_id, config)
    if refusal is not None:
        return refusal

    ingested = await run_in_threadpool(
        _store, visitor.sandbox_id, msg, config.sandbox.idle_ttl_seconds
    )

    if not ingested.created:
        response.status_code = 200
        return ingested.message

    enqueue: Enqueuer = getattr(state, "enqueue_message", enqueue_process_message)
    try:
        await run_in_threadpool(enqueue, ingested.message.message_id)
    except Exception:
        # The row is committed and stays queued; the worker's sweep picks it up (DV-033).
        log.exception("messages: enqueue failed for %s", ingested.message.message_id)
    return ingested.message
