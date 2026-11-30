"""The visitor's usage meter (``Usage`` in ``contracts/openapi.yaml``, ``config.yaml`` budget)."""

from decimal import Decimal
from typing import Literal
from uuid import UUID

import psycopg
from pydantic import BaseModel

from dv_api.config import BudgetConfig


class Usage(BaseModel):
    used_usd: float
    limit_usd: float
    fraction_used: float
    state: Literal["ok", "near_cap", "at_capacity"]
    # Optional but not nullable in the contract, so left out until DV-071 can estimate it: serve
    # with response_model_exclude_none.
    messages_remaining_estimate: int = None  # type: ignore[assignment]
    global_state: Literal["ok", "at_capacity"]


def read_usage(conn: psycopg.Connection, session_id: UUID, budget: BudgetConfig) -> Usage:
    """What the session has spent, and whether today's global cap (UTC day) is reached."""
    row = conn.execute(
        "SELECT spent_usd, coalesce((SELECT spent_usd FROM daily_spend"
        "  WHERE day_utc = date_trunc('day', now() AT TIME ZONE 'UTC')), 0)"
        " FROM sessions WHERE session_id = %s",
        (session_id,),
    ).fetchone()
    if row is None:
        raise LookupError(f"session {session_id} does not exist")
    spent, spent_today = row
    # Decimal throughout: as floats, 0.8 * 0.15 is just above 0.12 and the warning comes late.
    limit = Decimal(str(budget.per_session_usd))
    state: Literal["ok", "near_cap", "at_capacity"] = "ok"
    if spent >= limit:
        state = "at_capacity"
    elif spent >= limit * Decimal(str(budget.near_cap_ratio)):
        state = "near_cap"
    return Usage(
        used_usd=float(spent),
        limit_usd=float(limit),
        fraction_used=float(spent / limit),
        state=state,
        global_state=(
            "at_capacity" if spent_today >= Decimal(str(budget.global_daily_usd)) else "ok"
        ),
    )
