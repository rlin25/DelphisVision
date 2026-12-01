"""Sandbox reads (DV-025): ``GET /v1/graph``, ``/v1/decisions/{decision_id}`` and ``/v1/usage``.

Contract: ``contracts/openapi.yaml``. The visitor's sandbox comes from the session cookie only.
Without an active session (no valid cookie, or its sandbox is not ready) each answers 404 with an
``Error`` body (``not_found``). An unknown decision answers the same 404.

``GET /v1/live/graph`` and ``/v1/live/decisions/{decision_id}`` are the same reads for the one
owner sandbox Slack feeds (:func:`dv_api.slack.owner_sandbox_id`), for the unlisted ``/live`` page.
They ignore any cookie, never create a session, never spend budget, and answer 404 while the owner
sandbox is not ready (``make reset-live`` has not run, or is running).
"""

import uuid
from collections.abc import Callable

import psycopg
from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from dv_api.config import Config
from dv_api.db import connect
from dv_api.graph import DecisionDetail, GraphSnapshot, decision_detail, graph_snapshot
from dv_api.sandboxes import active_sandbox
from dv_api.slack import owner_sandbox_id
from dv_api.usage import Usage, read_usage

router = APIRouter()

_NO_SESSION = "No active session. POST /session first."
_NO_OWNER_SANDBOX = "The live sandbox is not ready. Run make reset-live."


def _not_found(message: str = _NO_SESSION) -> JSONResponse:
    return JSONResponse({"code": "not_found", "message": message}, status_code=404)


def _session_id(request: Request) -> uuid.UUID | None:
    config: Config = request.app.state.config
    try:
        return uuid.UUID(request.cookies.get(config.sessions.cookie_name) or "")
    except ValueError:
        return None


async def _for_sandbox[T](
    request: Request, read: Callable[[psycopg.Connection, uuid.UUID, uuid.UUID], T]
) -> T | JSONResponse:
    """``read(conn, sandbox_id, session_id)`` on the visitor's sandbox, or the no-session 404."""
    session_id = _session_id(request)
    if session_id is None:
        return _not_found()

    def run() -> T | JSONResponse:
        with connect(autocommit=True) as conn:
            sandbox_id = active_sandbox(conn, session_id)
            if sandbox_id is None:
                return _not_found()
            return read(conn, sandbox_id, session_id)

    return await run_in_threadpool(run)


@router.get("/graph", response_model=GraphSnapshot, response_model_exclude_unset=True)
async def get_graph(request: Request) -> GraphSnapshot | JSONResponse:
    return await _for_sandbox(request, lambda conn, sandbox, _: graph_snapshot(conn, sandbox))


@router.get(
    "/decisions/{decision_id}", response_model=DecisionDetail, response_model_exclude_unset=True
)
async def get_decision(request: Request, decision_id: str) -> DecisionDetail | JSONResponse:
    result = await _for_sandbox(
        request, lambda conn, sandbox, _: decision_detail(conn, sandbox, decision_id)
    )
    if result is None:
        return _not_found(f"No decision {decision_id} in this sandbox.")
    return result


@router.get("/usage", response_model=Usage, response_model_exclude_none=True)
async def get_usage(request: Request) -> Usage | JSONResponse:
    config: Config = request.app.state.config
    return await _for_sandbox(
        request, lambda conn, _, session: read_usage(conn, session, config.budget)
    )


# ---------------------------------------------------------------------------
# /live: the owner sandbox, read-only
# ---------------------------------------------------------------------------


async def _for_owner_sandbox[T](
    request: Request, read: Callable[[psycopg.Connection, uuid.UUID], T]
) -> T | JSONResponse:
    """``read(conn, sandbox_id)`` on the owner sandbox, or 404 while it is not ready."""
    config: Config = request.app.state.config

    def run() -> T | JSONResponse:
        with connect(autocommit=True) as conn:
            sandbox_id = owner_sandbox_id(conn, config)
            if sandbox_id is None:
                return _not_found(_NO_OWNER_SANDBOX)
            return read(conn, sandbox_id)

    return await run_in_threadpool(run)


@router.get("/live/graph", response_model=GraphSnapshot, response_model_exclude_unset=True)
async def get_live_graph(request: Request) -> GraphSnapshot | JSONResponse:
    return await _for_owner_sandbox(request, graph_snapshot)


@router.get(
    "/live/decisions/{decision_id}",
    response_model=DecisionDetail,
    response_model_exclude_unset=True,
)
async def get_live_decision(request: Request, decision_id: str) -> DecisionDetail | JSONResponse:
    result = await _for_owner_sandbox(
        request, lambda conn, sandbox: decision_detail(conn, sandbox, decision_id)
    )
    if result is None:
        return _not_found(f"No decision {decision_id} in the live sandbox.")
    return result
