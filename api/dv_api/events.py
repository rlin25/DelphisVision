"""``GET /v1/events``: the visitor's sandbox event stream over SSE.

Contract: ``contracts/openapi.yaml`` (``/events``), ``contracts/events.schema.json``.

The stream is ``sbx:{sandbox_id}:events`` in Redis, filled by the outbox publisher (DV-023). Each
entry ID is ``{seq}-0`` and is sent as the SSE ``id``, so a reconnecting browser's ``Last-Event-ID``
names the last ``seq`` it received.

* Without ``Last-Event-ID`` the stream starts after the newest entry. Clients subscribe first and
  then fetch ``/graph``, dropping events whose ``version_counter`` the snapshot already covers.
* With ``Last-Event-ID: N-0`` the stream resumes at ``seq`` N+1. Because ``seq`` is gap-free, the
  catch-up is complete exactly when the first entry after N is N+1 (or nothing after N was ever
  published). Otherwise the stream no longer holds what the client missed: the server sends one
  ``system.resync`` envelope (reason ``stream_trimmed``), carrying the newest entry's ID, and then
  continues live from there. An ID ahead of every ``seq`` this sandbox has committed means the
  client's state came from an earlier sandbox behind the same cookie (reason
  ``sandbox_reprovisioned``). ``published_at`` cannot decide that: it commits after the ``XADD``.
* The start position is read before the response opens, so an event published after a client sees
  the stream open is never skipped. The first frame carries that position as its SSE ``id``, so a
  browser that drops before its first event still reconnects with a ``Last-Event-ID``.
* The same gap check runs on every live entry, so a consumer that falls behind the stream's trim
  also gets a resync rather than a silent hole.
* A comment line is sent every ``events.sse_heartbeat_seconds`` while nothing else is, so idle
  connections survive proxies. Before each one the sandbox is checked; once it has expired the
  stream ends, and the browser's reconnect gets the no-session 404 (DV-073).

``GET /v1/live/events`` is the same stream for the one owner sandbox Slack feeds (the unlisted
``/live`` page). It needs no session and ignores any cookie. While ``make reset-live`` holds the
owner sandbox out of service the stream ends at its next heartbeat and a reconnect gets 404 until
it is ready again; the reset's own ``system.resync`` then tells the page to refetch.

``system.resync`` is a per-connection message, not an outbox row: its ``event_id`` and
``version_counter`` are the newest published ``seq``, the position the stream continues from.
"""

import json
import logging
import os
import re
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import psycopg
import redis
import redis.asyncio as aioredis
from fastapi import APIRouter, Cookie, Header, Request
from fastapi.responses import JSONResponse, StreamingResponse

from dv_api.config import Config
from dv_api.outbox import stream_id_for, stream_key
from dv_api.slack import owner_bank_id

log = logging.getLogger(__name__)

# contracts/config.yaml events.sse_heartbeat_seconds; DV-020's config loader will supply it.
DEFAULT_HEARTBEAT_SECONDS = 15.0
# Browser reconnect delay suggested in the stream's first frame.
RETRY_MS = 2000
# Entries read per XREAD call.
READ_COUNT = 100

SESSION_COOKIE = "dv_session"
# A sandbox a session may use (ghost-state-machine.md section 8): ready and not past its expiry,
# even if the sandbox sweep has not marked it expiring yet.
_USABLE = "b.state = 'ready' AND (b.expires_at IS NULL OR b.expires_at > now())"
_EVENT_ID = re.compile(r"^(\d+)(?:-0)?$")

router = APIRouter()


def heartbeat_seconds() -> float:
    return float(os.environ.get("SSE_HEARTBEAT_SECONDS", DEFAULT_HEARTBEAT_SECONDS))


def parse_event_id(value: str | None) -> int | None:
    """``seq`` named by a ``Last-Event-ID`` (``N-0`` or ``N``), or None if it is not one of ours."""
    if value is None:
        return None
    match = _EVENT_ID.match(value.strip())
    return int(match.group(1)) if match else None


def _seq(entry_id: bytes | str) -> int:
    text = entry_id.decode() if isinstance(entry_id, bytes) else entry_id
    return int(text.split("-", 1)[0])


def frame(data: str, *, event_id: str | None = None) -> str:
    """One SSE message. ``data`` is compact JSON, so it never spans lines."""
    head = f"id: {event_id}\n" if event_id is not None else ""
    return f"{head}data: {data}\n\n"


def resync_envelope(sandbox_id: uuid.UUID, top_seq: int, reason: str) -> dict[str, Any]:
    return {
        "event_id": stream_id_for(top_seq),
        "sandbox_id": str(sandbox_id),
        "type": "system.resync",
        "version_counter": top_seq,
        "origin": "system",
        "transaction_id": str(uuid.uuid4()),
        "ts": datetime.now(UTC).isoformat(),
        "caused_by_visitor": False,
        "payload": {"reason": reason},
    }


@dataclass(frozen=True)
class StreamTarget:
    sandbox_id: uuid.UUID
    published_seq: int  # newest seq the outbox has marked published (0 if none)
    committed_seq: int  # newest seq committed, published or not (0 if none)


_TARGET_COLUMNS = (
    "b.sandbox_id,"
    " (SELECT coalesce(max(e.seq), 0) FROM event_log e"
    "   WHERE e.sandbox_id = b.sandbox_id AND e.published_at IS NOT NULL),"
    " b.event_counter"
)


async def _target(query: str, params: tuple[Any, ...]) -> StreamTarget | None:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError("DATABASE_URL is not set")
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
        cur = await conn.execute(query, params)  # type: ignore[arg-type]
        row = await cur.fetchone()
    if row is None:
        return None
    return StreamTarget(sandbox_id=row[0], published_seq=int(row[1]), committed_seq=int(row[2]))


async def resolve_session(session_cookie: str | None) -> StreamTarget | None:
    """The ready sandbox behind a ``dv_session`` cookie, or None."""
    if not session_cookie:
        return None
    try:
        session_id = uuid.UUID(session_cookie)
    except ValueError:
        return None
    return await _target(
        f"SELECT {_TARGET_COLUMNS} FROM sessions s JOIN sandboxes b USING (sandbox_id)"
        f" WHERE s.session_id = %s AND {_USABLE}",
        (session_id,),
    )


async def resolve_owner(config: Config) -> StreamTarget | None:
    """The owner sandbox Slack feeds (``/live``), when it is ready; never a visitor sandbox."""
    return await _target(
        f"SELECT {_TARGET_COLUMNS} FROM sandboxes b"
        f" WHERE b.bank_id = %s AND b.kind = 'slack' AND {_USABLE}",
        (owner_bank_id(config),),
    )


async def _still_usable(sandbox_id: uuid.UUID) -> bool:
    """Whether the sandbox can still be used. A database error counts as yes; the next check
    decides."""
    try:
        async with await psycopg.AsyncConnection.connect(
            os.environ.get("DATABASE_URL", ""), autocommit=True
        ) as conn:
            cur = await conn.execute(
                f"SELECT 1 FROM sandboxes b WHERE b.sandbox_id = %s AND {_USABLE}", (sandbox_id,)
            )
            return await cur.fetchone() is not None
    except psycopg.Error:
        log.warning("events: cannot check sandbox %s; keeping the stream open", sandbox_id)
        return True


def redis_client() -> aioredis.Redis:
    """Async Redis client for REDIS_URL. The app's lifespan owns one per event loop."""
    url = os.environ.get("REDIS_URL")
    if not url:
        raise RuntimeError("REDIS_URL is not set")
    return aioredis.Redis.from_url(url)


async def _top_seq(r: aioredis.Redis, key: str, fallback: int) -> int:
    newest = await r.xrevrange(key, count=1)
    return _seq(newest[0][0]) if newest else fallback


async def _start(
    r: aioredis.Redis, target: StreamTarget, key: str, last_event_id: str | None
) -> tuple[int, str | None]:
    """Where to resume reading (the last seq the client has) and the resync reason, if any."""
    if last_event_id is None:
        return await _top_seq(r, key, 0), None
    last = parse_event_id(last_event_id)
    if last is None:
        return await _top_seq(r, key, target.published_seq), "stream_trimmed"
    if last > target.committed_seq:
        return await _top_seq(r, key, target.published_seq), "sandbox_reprovisioned"
    if last < target.published_seq:
        following = await r.xrange(key, min=f"({stream_id_for(last)}", count=1)
        if not following or _seq(following[0][0]) != last + 1:
            return await _top_seq(r, key, target.published_seq), "stream_trimmed"
    return last, None


async def event_stream(
    r: aioredis.Redis, target: StreamTarget, cursor: int, reason: str | None
) -> AsyncIterator[str]:
    """Frames from ``cursor`` on, where ``cursor`` and ``reason`` come from :func:`_start`."""
    key = stream_key(target.sandbox_id)
    block_ms = max(1, int(heartbeat_seconds() * 1000))
    # A pending resync carries its own id, so a drop before it arrives repeats the resync.
    position = f"id: {stream_id_for(cursor)}\n" if reason is None else ""
    yield f"{position}retry: {RETRY_MS}\n\n"
    while True:
        if reason is not None:
            if cursor < 1:
                # Nothing was ever published here, so there is no position to resync to. The
                # client receives every event from seq 1.
                log.warning("events: %s resync with an empty stream; streaming from 1", key)
            else:
                envelope = json.dumps(
                    resync_envelope(target.sandbox_id, cursor, reason), separators=(",", ":")
                )
                yield frame(envelope, event_id=stream_id_for(cursor))
            reason = None
        reply = await r.xread({key: stream_id_for(cursor)}, count=READ_COUNT, block=block_ms)
        if not reply:
            if not await _still_usable(target.sandbox_id):
                # The sandbox expired. Ending the stream makes the browser reconnect, receive the
                # no-session 404 and call POST /session for a fresh sandbox.
                return
            yield ": heartbeat\n\n"
            continue
        for entry_id, fields in reply[0][1]:
            seq = _seq(entry_id)
            if seq != cursor + 1:
                cursor, reason = await _top_seq(r, key, seq), "stream_trimmed"
                break
            yield frame(fields[b"data"].decode(), event_id=stream_id_for(seq))
            cursor = seq


async def _retry_only() -> AsyncIterator[str]:
    yield f"retry: {RETRY_MS}\n\n"


def _unavailable() -> JSONResponse:
    return JSONResponse(
        {"code": "unavailable", "message": "Event stream is unavailable."}, status_code=503
    )


async def _stream(
    r: aioredis.Redis, target: StreamTarget, last_event_id: str | None
) -> StreamingResponse:
    try:
        cursor, reason = await _start(r, target, stream_key(target.sandbox_id), last_event_id)
        frames = event_stream(r, target, cursor, reason)
    except redis.RedisError:
        # EventSource never reconnects after a non-200, so end a 200 stream and let it retry.
        log.exception("events: cannot read the stream position; asking the client to retry")
        frames = _retry_only()
    return StreamingResponse(
        frames,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/events", response_model=None)
async def get_events(
    request: Request,
    dv_session: str | None = Cookie(default=None),
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
) -> StreamingResponse | JSONResponse:
    r: aioredis.Redis | None = getattr(request.app.state, "redis", None)
    if r is None:
        return _unavailable()
    target = await resolve_session(dv_session)
    if target is None:
        return JSONResponse(
            {"code": "not_found", "message": "No active session. POST /session first."},
            status_code=404,
        )
    return await _stream(r, target, last_event_id)


@router.get("/live/events", response_model=None)
async def get_live_events(
    request: Request,
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
) -> StreamingResponse | JSONResponse:
    r: aioredis.Redis | None = getattr(request.app.state, "redis", None)
    if r is None:
        return _unavailable()
    target = await resolve_owner(request.app.state.config)
    if target is None:
        return JSONResponse(
            {"code": "not_found", "message": "The live sandbox is not ready. Run make reset-live."},
            status_code=404,
        )
    return await _stream(r, target, last_event_id)
