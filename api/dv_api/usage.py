"""The visitor's usage meter (``Usage`` in ``contracts/openapi.yaml``, ``config.yaml`` budget).

Spend is summed from ``usage_ledger`` (the per-row record of every model call and Hindsight spend),
never from a cached total, so the meter and the global cap read the same numbers.
"""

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


def usage_from_spend(spent: Decimal, spent_today: Decimal, budget: BudgetConfig) -> Usage:
    """The meter for a session that has spent ``spent`` while everyone spent ``spent_today``.

    Pure, so the ingest gate (DV-071) can apply the same thresholds the meter shows.
    """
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


def read_spend(conn: psycopg.Connection, session_id: UUID) -> tuple[Decimal, Decimal]:
    """The session's counted spend and today's (UTC day) counted spend, from ``usage_ledger``.

    Only ``counted`` rows count: the writer leaves failed attempts and synthetic checks uncounted
    (``budget.count_failed_attempts``, ``monitoring.counted_in_budget``). Raises LookupError if the
    session does not exist.
    """
    row = conn.execute(
        "SELECT (SELECT coalesce(sum(cost_usd), 0) FROM usage_ledger"
        "   WHERE session_id = s.session_id AND counted),"
        " coalesce((SELECT spent_usd FROM daily_spend"
        "   WHERE day_utc = date_trunc('day', now() AT TIME ZONE 'UTC')), 0)"
        " FROM sessions s WHERE s.session_id = %s",
        (session_id,),
    ).fetchone()
    if row is None:
        raise LookupError(f"session {session_id} does not exist")
    return Decimal(row[0]), Decimal(row[1])


def read_usage(conn: psycopg.Connection, session_id: UUID, budget: BudgetConfig) -> Usage:
    """What the session has spent, and whether today's global cap (UTC day) is reached."""
    spent, spent_today = read_spend(conn, session_id)
    return usage_from_spend(spent, spent_today, budget)
