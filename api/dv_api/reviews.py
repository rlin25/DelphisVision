"""``POST /v1/reviews/{ghost_id}``: approve or reject a ghost from the sim chat (DV-043).

Contract: ``contracts/openapi.yaml`` (``/reviews/{ghost_id}``, ``ReviewIn``, ``ReviewResult``),
``contracts/ghost-state-machine.md`` sections 3, 4 and 7 ("Review actions are idempotent on
``transaction_id``. A second click on the same button returns the first result.").

1. The visitor's sandbox comes from the session cookie only; no active session, or a ghost that is
   not in that sandbox, answers 404.
2. Per-session rate limit ``rate_limits.review_actions_per_session_per_minute``: 429
   ``rate_limited`` with ``Retry-After``. A Redis outage lets the review through.
3. ``approve`` runs :func:`dv_api.review.approve_ghost`, ``reject`` runs DV-042's
   :func:`dv_api.ghost_lifecycle.reject_ghost` (until that lands, a reject answers 503
   ``unavailable``). Both are idempotent on ``transaction_id``: a repeat returns
   the stored first result with the first status code (200 or 409) and changes nothing.
4. After commit the sandbox's events are published, and an applied approval queues
   ``dv.retain_version`` (DECISIONS.md: retained into Hindsight only after approval).
5. A review is sandbox activity (section 8): the sandbox's idle expiry moves out.
"""

import asyncio
import logging
import uuid
from typing import Literal

import psycopg
import redis
import redis.asyncio as aioredis
from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from dv_api.config import Config
from dv_api.db import connect
from dv_api.ratelimit import (
    RATE_LIMIT_TIMEOUT_SECONDS,
    check_review_rate_limit,
    error_response,
    too_many_requests,
)
from dv_api.review import (
    RetainEnqueuer,
    ReviewOutcome,
    after_commit,
    approve_ghost,
    enqueue_retain_version,
    stored_result,
    terminal_result,
)
from dv_api.sandboxes import active_sandbox

log = logging.getLogger(__name__)

router = APIRouter()

_NO_SESSION = "No active session. Start one with POST /session."


class ReviewIn(BaseModel):
    action: Literal["approve", "reject"]
    transaction_id: uuid.UUID
    origin: Literal["external", "system"]
    # Optional but not nullable in the contract.
    actor_id: str = None  # type: ignore[assignment]


class ReviewResult(BaseModel):
    ghost_id: str
    result: Literal[
        "applied",
        "rejected",
        "conflict",
        "expired",
        "target_moved",
        "lost_to_competing",
        "duplicate",
    ]
    decision_id: str | None = None
    version: int | None = None


def _session_id(request: Request, config: Config) -> uuid.UUID | None:
    try:
        return uuid.UUID(request.cookies.get(config.sessions.cookie_name) or "")
    except ValueError:
        return None


def _review(
    session_id: uuid.UUID,
    ghost_id: str,
    review: ReviewIn,
    *,
    idle_ttl_seconds: int,
    publisher: redis.Redis | None,
    enqueue_retain: RetainEnqueuer | None,
) -> ReviewOutcome | JSONResponse:
    with connect() as conn:
        sandbox_id = active_sandbox(conn, session_id)
        conn.commit()
        if sandbox_id is None:
            return error_response(404, "not_found", _NO_SESSION)
        actor = review.actor_id or f"visitor:{session_id}"
        try:
            if review.action == "approve":
                outcome = approve_ghost(
                    conn,
                    sandbox_id,
                    ghost_id,
                    transaction_id=review.transaction_id,
                    actor_id=actor,
                    origin=review.origin,
                    source="sim",
                    redis_client=publisher,
                    enqueue_retain=enqueue_retain,
                )
            else:
                outcome = _reject(conn, sandbox_id, ghost_id, review, actor, publisher)
        except LookupError:  # GhostNotFound of dv_api.review or dv_api.ghost_lifecycle
            return error_response(404, "not_found", f"No pending change {ghost_id} here.")
        except RejectUnavailable:
            return error_response(503, "unavailable", "Rejecting is not available yet.")
        with conn.transaction():
            conn.execute(
                "UPDATE sandboxes SET last_active_at = now(),"
                " expires_at = now() + %s * interval '1 second'"
                " WHERE sandbox_id = %s AND expires_at IS NOT NULL",
                (idle_ttl_seconds, sandbox_id),
            )
    return outcome


class RejectUnavailable(RuntimeError):
    """``dv_api.ghost_lifecycle.reject_ghost`` (DV-042) is not in this build yet."""


def _reject(
    conn: psycopg.Connection,
    sandbox_id: uuid.UUID,
    ghost_id: str,
    review: ReviewIn,
    actor: str,
    publisher: redis.Redis | None,
) -> ReviewOutcome:
    """Section 4 through DV-042's ``reject_ghost``, mapped onto the ``ReviewResult`` values."""
    try:
        from dv_api.ghost_lifecycle import reject_ghost
    except ImportError as exc:
        raise RejectUnavailable(str(exc)) from exc

    with conn.transaction():
        previous = stored_result(conn, sandbox_id, review.transaction_id)
    if previous is not None:  # a repeat of any earlier review: its first result
        return previous
    done = reject_ghost(
        conn,
        sandbox_id,
        ghost_id,
        transaction_id=review.transaction_id,
        origin=review.origin,
        actor_id=actor,
    )
    if done.result == "applied":
        result = "rejected"
    elif done.result == "conflict":
        result = terminal_result(done.ghost_status)
    else:
        result = done.result
    outcome = ReviewOutcome(sandbox_id, ghost_id, result, duplicate=done.duplicate)
    after_commit(conn, outcome, redis_client=publisher, enqueue_retain=None)
    return outcome


@router.post(
    "/reviews/{ghost_id}",
    response_model=ReviewResult,
    responses={
        409: {
            "model": ReviewResult,
            "description": "Ghost already resolved, expired, replaced by a competing approval,"
            " or its target moved",
        },
        404: {"description": "Unknown ghost"},
    },
)
async def post_review(ghost_id: str, review: ReviewIn, request: Request) -> JSONResponse:
    state = request.app.state
    config: Config = state.config
    session_id = _session_id(request, config)
    if session_id is None:
        return error_response(404, "not_found", _NO_SESSION)

    r: aioredis.Redis | None = getattr(state, "redis", None)
    if r is not None:
        try:
            async with asyncio.timeout(RATE_LIMIT_TIMEOUT_SECONDS):
                wait = await check_review_rate_limit(r, session_id, config)
        except (redis.RedisError, TimeoutError):
            log.warning("reviews: rate limiter unavailable, allowing the review")
            wait = None
        if wait is not None:
            return too_many_requests(
                "rate_limited", "That's a lot of reviews at once. Try again in a moment.", wait
            )

    outcome = await run_in_threadpool(
        _review,
        session_id,
        ghost_id,
        review,
        idle_ttl_seconds=config.sandbox.idle_ttl_seconds,
        publisher=getattr(state, "publisher", None),
        enqueue_retain=getattr(state, "enqueue_retain", enqueue_retain_version),
    )
    if isinstance(outcome, JSONResponse):
        return outcome
    body = ReviewResult.model_validate(outcome.body())
    return JSONResponse(body.model_dump(), status_code=outcome.http_status)
