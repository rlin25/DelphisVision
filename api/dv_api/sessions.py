"""``POST /v1/session``: start or resume the visitor's sandbox (DV-021).

Contract: ``contracts/openapi.yaml`` (``/session``), ``contracts/config.yaml`` ``sessions``.

The ``dv_session`` cookie holds the session ID. A new session is limited per address. Only a salted
hash of the address is stored. The salt is random, made on first use and kept in Redis, so it is
shared by every API process and never sits in Postgres or its backups next to the hashes.

While the synthetic check says the demo is resting (DV-076), a new visitor gets 503 ``resting``
and a returning one keeps the session with ``demo_state = resting``.
"""

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import uuid
from datetime import datetime
from pathlib import Path
from typing import Literal

import psycopg
import redis
import redis.asyncio as aioredis
from fastapi import APIRouter, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from dv_api.config import Config, ConfigError
from dv_api.db import connect
from dv_api.health import demo_resting
from dv_api.memory import MemoryLayer
from dv_api.ratelimit import error_response, too_many_requests
from dv_api.sandboxes import (
    AtCapacity,
    ProvisioningFailed,
    Session,
    SessionLimitReached,
    resume_session,
    start_session,
)
from dv_api.usage import Usage, read_usage

log = logging.getLogger(__name__)

SALT_KEY = "dv:session_ip_salt"
# The shared client has no socket timeout (event streams block on it), so bound our calls here.
SALT_TIMEOUT_SECONDS = 2.0

router = APIRouter()


class SessionInfo(BaseModel):
    usage: Usage
    suggested_prompts: list[str]
    demo_state: Literal["live", "resting"]
    # Optional but not nullable in the contract, and always known here.
    sandbox_expires_at: datetime = None  # type: ignore[assignment]


def load_suggested_prompts(config: Config) -> list[str]:
    """The seed file's suggested prompts, read once at startup."""
    path = Path(config.seed.path)
    try:
        seed = json.loads(path.read_text(encoding="utf-8"))
        return [prompt["text"] for prompt in seed["suggested_prompts"]]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        problem = f"seed.path: cannot read suggested_prompts ({type(exc).__name__}: {exc})"
        raise ConfigError(str(path), [problem]) from None


def client_address(request: Request) -> str:
    """The visitor's address; an IPv6 visitor counts as its whole /64 network.

    Caddy is the only public entry and appends the address it saw to ``X-Forwarded-For``, so only
    the last entry is trusted, and only when the direct peer is on our private network.
    """
    peer = request.client.host if request.client else ""
    address = _parse_ip(peer)
    if address is not None and address.is_private:
        forwarded = ",".join(request.headers.getlist("x-forwarded-for"))
        address = _parse_ip(forwarded.rsplit(",", 1)[-1].strip()) or address
    if address is None:
        return peer
    if isinstance(address, ipaddress.IPv6Address):
        return str(ipaddress.ip_network((address, 64), strict=False))
    return str(address)


def _parse_ip(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


async def _hash_address(r: aioredis.Redis, address: str) -> str:
    salt = await r.get(SALT_KEY)
    if salt is None:
        await r.set(SALT_KEY, secrets.token_hex(32), nx=True)
        salt = await r.get(SALT_KEY)  # whichever process won
    if salt is None:
        raise redis.RedisError("the address salt could not be stored")
    return hmac.new(salt, address.encode(), hashlib.sha256).hexdigest()


def _resume(cookie: str | None, config: Config) -> tuple[Session, Usage] | None:
    try:
        session_id = uuid.UUID(cookie or "")
    except ValueError:
        return None
    with connect(autocommit=True) as conn:
        session = resume_session(conn, session_id)
        return (session, read_usage(conn, session_id, config.budget)) if session else None


def _start(memory: MemoryLayer, config: Config, ip_hash: str) -> tuple[Session, Usage]:
    with connect(autocommit=True) as conn:
        session = start_session(conn, memory, config, ip_hash)
        return session, read_usage(conn, session.session_id, config.budget)


@router.post("/session", response_model=SessionInfo, response_model_exclude_none=True)
async def post_session(request: Request, response: Response) -> SessionInfo | JSONResponse:
    state = request.app.state
    config: Config = state.config
    resting = await demo_resting(state.redis, config)
    try:
        found = await run_in_threadpool(
            _resume, request.cookies.get(config.sessions.cookie_name), config
        )
        if found is None:
            if resting:
                return error_response(503, "resting", "The demo is resting. Try again soon.")
            if state.redis is None:
                return error_response(
                    503, "unavailable", "The demo is unavailable. Try again soon."
                )
            async with asyncio.timeout(SALT_TIMEOUT_SECONDS):
                ip_hash = await _hash_address(state.redis, client_address(request))
            found = await run_in_threadpool(_start, state.memory, config, ip_hash)
    except SessionLimitReached as exc:
        return too_many_requests(
            "session_limit",
            "Too many new sessions from your network. Try again later.",
            exc.retry_after_seconds,
        )
    except AtCapacity:
        return too_many_requests(
            "at_capacity", "The demo is at capacity. Try again in a few minutes."
        )
    except ProvisioningFailed:
        return error_response(503, "resting", "The demo is resting. Try again soon.")
    except (psycopg.Error, redis.RedisError, TimeoutError):
        log.exception("session: storage unavailable")
        return error_response(503, "unavailable", "The demo is unavailable. Try again soon.")

    session, usage = found
    response.set_cookie(
        config.sessions.cookie_name,
        str(session.session_id),
        max_age=config.sessions.cookie_ttl_seconds,
        path=config.sessions.cookie_path,
        secure=config.app.public_base_url.startswith("https://"),
        httponly=True,
        samesite="lax",
    )
    return SessionInfo(
        usage=usage,
        suggested_prompts=state.suggested_prompts,
        demo_state="resting" if resting else "live",
        sandbox_expires_at=session.sandbox_expires_at,
    )
