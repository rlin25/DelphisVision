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

``POST /v1/messages/{message_id}/retry`` (DV-074) re-queues a ``failed`` message of the visitor's
sandbox: the "couldn't process, try again" button. It counts as a message for the rate limit and
the budget (it costs a model call again); the failed attempt itself was never counted. Repeating it
while the message is queued or processing answers 202 again and queues nothing more.
"""

import asyncio
import logging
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
from dv_api.ratelimit import (
    RATE_LIMIT_TIMEOUT_SECONDS,
    check_message_rate_limit,
    error_response,
    seconds_until_next_utc_day,
    too_many_requests,
)
from dv_api.usage import read_usage

log = logging.getLogger(__name__)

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
        return too_many_requests(
            "at_capacity",
            "The demo is at capacity for today. You can still explore the graph and review"
            " pending changes; new messages open again tomorrow.",
            seconds_until_next_utc_day(),
        )
    if usage.state == "at_capacity":
        # The session budget never refills, so there is no wait to suggest.
        return too_many_requests(
            "at_capacity",
            "The demo is at capacity for this session. You can still explore the graph and"
            " review pending changes.",
        )
    return None


async def _refuse(
    r: aioredis.Redis | None, session_id: uuid.UUID, config: Config
) -> JSONResponse | None:
    """429 for the message rate limit (a retry counts as a message) or the budget, else None."""
    if r is not None:
        try:
            async with asyncio.timeout(RATE_LIMIT_TIMEOUT_SECONDS):
                wait = await check_message_rate_limit(r, session_id, config)
        except (redis.RedisError, TimeoutError):
            # The budget below still caps spend, so a Redis outage does not stop the demo.
            log.warning("messages: rate limiter unavailable, allowing the message")
            wait = None
        if wait is not None:
            return too_many_requests("rate_limited", "Slow down a little.", wait)
    return await run_in_threadpool(_budget_refusal, session_id, config)


def _store(sandbox_id: uuid.UUID, msg: MessageIn, ttl: int) -> Ingested:
    with connect(autocommit=True) as conn:
        return insert_message(conn, sandbox_id, msg, ttl)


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
        return error_response(413, "too_long", f"Messages are limited to {limit} characters.")

    visitor = await run_in_threadpool(_visitor, request.cookies.get(config.sessions.cookie_name))
    if visitor is None:
        return error_response(404, "not_found", "No active session. Start one with POST /session.")

    refusal = await _refuse(state.redis, visitor.session_id, config)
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


RetryState = Literal["requeued", "pending", "not_failed", "not_found"]


def message_retry_state(
    conn: psycopg.Connection, sandbox_id: uuid.UUID, message_id: uuid.UUID
) -> RetryState:
    """What a retry would do now, without doing it: ``requeued`` means the message is failed."""
    row = conn.execute(
        "SELECT status::text FROM messages WHERE message_id = %s AND sandbox_id = %s",
        (message_id, sandbox_id),
    ).fetchone()
    if row is None:
        return "not_found"
    if row[0] == "failed":
        return "requeued"
    return "pending" if row[0] in ("queued", "processing") else "not_failed"


def requeue_failed_message(
    conn: psycopg.Connection, sandbox_id: uuid.UUID, message_id: uuid.UUID
) -> RetryState:
    """Put a ``failed`` message back to ``queued`` and resolve its open dead letters.

    Returns ``requeued`` only for the call that moved it; a concurrent or repeated retry gets the
    state it finds. Commits before returning, so the worker can claim it once enqueued.
    """
    with conn.transaction():
        row = conn.execute(
            "UPDATE messages SET status = 'queued', error = NULL, processed_at = NULL"
            " WHERE message_id = %s AND sandbox_id = %s AND status = 'failed'"
            " RETURNING message_id",
            (message_id, sandbox_id),
        ).fetchone()
        if row is None:
            state = message_retry_state(conn, sandbox_id, message_id)
            return "pending" if state == "requeued" else state
        conn.execute(
            "UPDATE dead_letters SET resolved_at = now()"
            " WHERE message_id = %s AND resolved_at IS NULL",
            (message_id,),
        )
    return "requeued"


def _retry_state(sandbox_id: uuid.UUID, message_id: uuid.UUID, *, requeue: bool) -> RetryState:
    with connect(autocommit=True) as conn:
        if requeue:
            return requeue_failed_message(conn, sandbox_id, message_id)
        return message_retry_state(conn, sandbox_id, message_id)


@router.post(
    "/messages/{message_id}/retry",
    status_code=202,
    response_class=Response,
    responses={
        202: {"description": "Re-queued"},
        404: {"description": "Unknown message"},
        409: {"description": "Message is not in a failed state"},
    },
)
async def retry_message(message_id: uuid.UUID, request: Request) -> Response:
    state = request.app.state
    config: Config = state.config

    visitor = await run_in_threadpool(_visitor, request.cookies.get(config.sessions.cookie_name))
    if visitor is None:
        return error_response(404, "not_found", "No active session. Start one with POST /session.")

    current = await run_in_threadpool(_retry_state, visitor.sandbox_id, message_id, requeue=False)
    if current == "not_found":
        return error_response(404, "not_found", "Unknown message.")
    if current == "not_failed":
        return error_response(409, "not_failed", "Only a failed message can be retried.")
    if current == "pending":
        return Response(status_code=202)  # already retried; nothing more to queue

    refusal = await _refuse(state.redis, visitor.session_id, config)
    if refusal is not None:
        return refusal

    result = await run_in_threadpool(_retry_state, visitor.sandbox_id, message_id, requeue=True)
    if result == "not_found":
        return error_response(404, "not_found", "Unknown message.")
    if result == "not_failed":
        return error_response(409, "not_failed", "Only a failed message can be retried.")
    if result == "requeued":
        enqueue: Enqueuer = getattr(state, "enqueue_message", enqueue_process_message)
        try:
            await run_in_threadpool(enqueue, message_id)
        except Exception:
            # Committed as queued; the worker's stale sweep enqueues it (DV-033).
            log.exception("messages: enqueue failed for retry of %s", message_id)
    return Response(status_code=202)
