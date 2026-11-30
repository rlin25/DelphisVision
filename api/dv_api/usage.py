"""The usage ledger and the visitor's meter (DV-071).

Contracts: ``Usage`` in ``contracts/openapi.yaml``, ``UsagePayload`` in
``contracts/events.schema.json``, ``usage_ledger`` in ``contracts/schema.sql``, ``config.yaml``
``budget`` and ``monitoring.counted_in_budget``, ``ghost-state-machine.md`` section 1 (step 3,
step i and the failure line).

* :func:`record_usage` is the one ledger writer. Every model call (classifier, adversary) and every
  Hindsight spend (retain, consolidation) goes through it, so the counting rules live in one place:
  failed attempts count only if ``budget.count_failed_attempts``; synthetic checks (kind
  ``synthetic``, or any row of a ``synthetic`` sandbox) count only if
  ``monitoring.counted_in_budget``. A counted row on a sandbox with a visitor session moves that
  session's meter and emits ``usage.updated`` through the outbox, in the caller's transaction.
* :func:`release_message_usage` un-counts a message's rows afterwards (a proposal refused by the
  pending-ghost cap, or a message that failed after its classifier call).
* Spend is summed from ``usage_ledger``, never from a cached total, so the meter, the per-session
  gate and the global daily cap (UTC day, ``daily_spend``) read the same numbers.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal, get_args
from uuid import UUID

import psycopg
from pydantic import BaseModel

from dv_api.config import BudgetConfig, Config, LlmConfig
from dv_api.outbox import write_event

LedgerKind = Literal[
    "classify", "adversary", "hindsight_retain", "hindsight_consolidate", "synthetic"
]
# contracts/schema.sql usage_ledger.kind CHECK (a test keeps these equal).
LEDGER_KINDS: frozenset[str] = frozenset(get_args(LedgerKind))

MeterState = Literal["ok", "near_cap", "at_capacity"]

# hindsight-adapter.md retain_version, measured in the spike (S3): one retained version costs about
# 3.4 LLM calls and about 2,650 input and 335 output tokens, consolidation included. Hindsight's
# responses carry no per-call usage we can attribute to a visitor (a clone even copies the source's
# ledger), so an approved change is charged this estimate.
RETAIN_ESTIMATE_LLM_CALLS = 3.4
RETAIN_ESTIMATE_TOKENS_IN = 2650
RETAIN_ESTIMATE_TOKENS_OUT = 335

_MTOK = Decimal(1_000_000)
_MICRO_USD = Decimal("0.000001")  # usage_ledger.cost_usd is numeric(10, 6)


class Usage(BaseModel):
    used_usd: float
    limit_usd: float
    fraction_used: float
    state: MeterState
    # Optional but not nullable in the contract: serve with response_model_exclude_none. Left out
    # until the session has a counted message to average over.
    messages_remaining_estimate: int = None  # type: ignore[assignment]
    global_state: Literal["ok", "at_capacity"]

    def event_payload(self) -> dict[str, float | str]:
        """``UsagePayload`` for the ``usage.updated`` event."""
        return {"used": self.used_usd, "limit": self.limit_usd, "state": self.state}


def price_tokens(llm: LlmConfig, model: str, tokens_in: int, tokens_out: int) -> Decimal:
    """Cost from ``llm.prices_usd_per_mtok``, rounded to the ledger's micro-dollars.

    Raises KeyError for a model with no price; config loading guarantees the configured models
    have one.
    """
    price = llm.prices_usd_per_mtok[model]
    raw = (
        Decimal(tokens_in) * Decimal(str(price.input))
        + Decimal(tokens_out) * Decimal(str(price.output))
    ) / _MTOK
    return raw.quantize(_MICRO_USD, rounding=ROUND_HALF_UP)


def usage_from_spend(
    spent: Decimal, spent_today: Decimal, budget: BudgetConfig, messages_counted: int = 0
) -> Usage:
    """The meter for a session that has spent ``spent`` on ``messages_counted`` messages while
    everyone spent ``spent_today``. Pure, so the ingest gate applies the thresholds the meter shows.
    """
    # Decimal throughout: as floats, 0.8 * 0.15 is just above 0.12 and the warning comes late.
    limit = Decimal(str(budget.per_session_usd))
    daily = Decimal(str(budget.global_daily_usd))
    state: MeterState = "ok"
    if spent >= limit:
        state = "at_capacity"
    elif spent >= limit * Decimal(str(budget.near_cap_ratio)):
        state = "near_cap"
    global_state: Literal["ok", "at_capacity"] = "at_capacity" if spent_today >= daily else "ok"
    remaining: int | None = None
    if state == "at_capacity" or global_state == "at_capacity":
        remaining = 0
    elif messages_counted > 0 and spent > 0:
        per_message = spent / messages_counted
        remaining = math.floor(min(limit - spent, daily - spent_today) / per_message)
    extra = {} if remaining is None else {"messages_remaining_estimate": remaining}
    return Usage(
        used_usd=float(spent),
        limit_usd=float(limit),
        fraction_used=float(spent / limit),
        state=state,
        global_state=global_state,
        **extra,
    )


@dataclass(frozen=True)
class Spend:
    session: Decimal  # the session's counted spend
    today: Decimal  # everyone's counted spend this UTC day
    messages: int  # distinct messages with a counted classifier row in this session


def read_spend(conn: psycopg.Connection, session_id: UUID) -> Spend:
    """The session's counted spend and today's (UTC day) counted spend, from ``usage_ledger``.

    Raises LookupError if the session does not exist.
    """
    row = conn.execute(
        "SELECT (SELECT coalesce(sum(cost_usd), 0) FROM usage_ledger"
        "   WHERE session_id = s.session_id AND counted),"
        " coalesce((SELECT spent_usd FROM daily_spend"
        "   WHERE day_utc = date_trunc('day', now() AT TIME ZONE 'UTC')), 0),"
        " (SELECT count(DISTINCT message_id) FROM usage_ledger"
        "   WHERE session_id = s.session_id AND counted AND kind = 'classify')"
        " FROM sessions s WHERE s.session_id = %s",
        (session_id,),
    ).fetchone()
    if row is None:
        raise LookupError(f"session {session_id} does not exist")
    return Spend(Decimal(row[0]), Decimal(row[1]), int(row[2]))


def read_usage(conn: psycopg.Connection, session_id: UUID, budget: BudgetConfig) -> Usage:
    """What the session has spent, and whether today's global cap (UTC day) is reached."""
    spend = read_spend(conn, session_id)
    return usage_from_spend(spend.session, spend.today, budget, spend.messages)


def global_state(conn: psycopg.Connection, budget: BudgetConfig) -> Literal["ok", "at_capacity"]:
    """``at_capacity`` once today's counted spend (UTC day, ``daily_spend``) reaches
    ``budget.global_daily_usd``. For senders with no visitor session (the Slack owner sandbox)."""
    row = conn.execute(
        "SELECT coalesce(sum(spent_usd), 0) FROM daily_spend"
        " WHERE day_utc = date_trunc('day', now() AT TIME ZONE 'UTC')"
    ).fetchone()
    spent_today = Decimal(row[0]) if row else Decimal(0)
    return "at_capacity" if spent_today >= Decimal(str(budget.global_daily_usd)) else "ok"


@dataclass(frozen=True)
class LedgerEntry:
    ledger_id: int
    session_id: UUID | None
    cost_usd: Decimal
    counted: bool
    usage: Usage | None  # the session's meter after this row; None when there is no session
    event_seq: int | None  # the usage.updated event's seq, when one was emitted


def record_usage(
    conn: psycopg.Connection,
    config: Config,
    *,
    kind: LedgerKind,
    sandbox_id: UUID | None,
    message_id: UUID | None = None,
    model: str | None = None,
    tokens_in: int = 0,
    tokens_out: int = 0,
    cost_usd: Decimal | None = None,
    failed: bool = False,
    transaction_id: UUID | None = None,
    emit: bool = True,
) -> LedgerEntry:
    """Write one ``usage_ledger`` row in the caller's transaction (the caller commits).

    ``cost_usd`` defaults to the tokens priced at ``model`` (zero when neither is given). The row
    belongs to the sandbox's visitor session, if it has one. ``counted`` follows the config:
    ``failed`` rows count only if ``budget.count_failed_attempts``; synthetic rows (kind
    ``synthetic`` or a ``synthetic`` sandbox) only if ``monitoring.counted_in_budget``.

    A counted row on a session emits ``usage.updated`` (origin ``system``) unless ``emit`` is false,
    with the message's ``transaction_id`` when there is a message (else ``transaction_id`` or a
    fresh one). The caller publishes after commit, like every outbox event.
    """
    if kind not in LEDGER_KINDS:
        raise ValueError(f"unknown usage_ledger kind {kind!r}")
    if cost_usd is None:
        cost_usd = price_tokens(config.llm, model, tokens_in, tokens_out) if model else Decimal(0)
    sandbox_kind: str | None = None
    session_id: UUID | None = None
    if sandbox_id is not None:
        row = conn.execute(
            "SELECT b.kind::text, s.session_id FROM sandboxes b"
            " LEFT JOIN sessions s ON s.sandbox_id = b.sandbox_id WHERE b.sandbox_id = %s",
            (sandbox_id,),
        ).fetchone()
        if row is not None:
            sandbox_kind, session_id = row
    counted = True
    if failed:
        counted = config.budget.count_failed_attempts
    if kind == "synthetic" or sandbox_kind == "synthetic":
        counted = counted and config.monitoring.counted_in_budget

    inserted = conn.execute(
        "INSERT INTO usage_ledger"
        " (sandbox_id, session_id, message_id, kind, tokens_in, tokens_out, cost_usd, counted)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (sandbox_id, session_id, message_id, kind, tokens_in, tokens_out, cost_usd, counted),
    ).fetchone()
    assert inserted is not None
    if counted and session_id is not None:
        _add_to_session(conn, session_id, cost_usd, 1 if kind == "classify" and message_id else 0)

    usage, seq = None, None
    if session_id is not None:
        usage = read_usage(conn, session_id, config.budget)
        if counted and emit and sandbox_id is not None:
            seq = _emit(conn, sandbox_id, usage, message_id, transaction_id)
    return LedgerEntry(int(inserted[0]), session_id, cost_usd, counted, usage, seq)


def record_retain_estimate(
    conn: psycopg.Connection,
    config: Config,
    *,
    sandbox_id: UUID,
    message_id: UUID | None = None,
    transaction_id: UUID | None = None,
) -> LedgerEntry:
    """Charge one retained version (and its consolidation) at the spike's measured estimate.

    Hindsight's own LLM is not in ``config.yaml``, so the tokens are priced at
    ``llm.classifier_model``. Call it once per ``retain_version`` after an approval.
    """
    return record_usage(
        conn,
        config,
        kind="hindsight_retain",
        sandbox_id=sandbox_id,
        message_id=message_id,
        model=config.llm.classifier_model,
        tokens_in=RETAIN_ESTIMATE_TOKENS_IN,
        tokens_out=RETAIN_ESTIMATE_TOKENS_OUT,
        transaction_id=transaction_id,
    )


def release_message_usage(
    conn: psycopg.Connection, config: Config, *, message_id: UUID, emit: bool = True
) -> LedgerEntry | None:
    """Stop counting every ledger row of a message, in the caller's transaction.

    For a proposal refused by ``review.max_pending_ghosts_per_sandbox`` ("not counted in the
    meter") and, unless ``budget.count_failed_attempts``, a message that failed after its model
    call. Returns the meter after the change, or None when nothing was counted.
    """
    rows = conn.execute(
        "UPDATE usage_ledger SET counted = false"
        " WHERE message_id = %s AND counted RETURNING sandbox_id, session_id, cost_usd, kind",
        (message_id,),
    ).fetchall()
    if not rows:
        return None
    sandbox_id, session_id = rows[0][0], rows[0][1]
    total = sum((Decimal(r[2]) for r in rows), Decimal(0))
    if session_id is None:
        return LedgerEntry(0, None, total, False, None, None)
    classified = any(r[3] == "classify" for r in rows)
    _add_to_session(conn, session_id, -total, -1 if classified else 0)
    usage = read_usage(conn, session_id, config.budget)
    seq = _emit(conn, sandbox_id, usage, message_id, None) if emit and sandbox_id else None
    return LedgerEntry(0, session_id, total, False, usage, seq)


def _add_to_session(
    conn: psycopg.Connection, session_id: UUID, cost: Decimal, messages: int
) -> None:
    # sessions.spent_usd and messages_counted mirror the ledger for the health panel; the meter
    # itself always sums the ledger.
    conn.execute(
        "UPDATE sessions SET spent_usd = greatest(spent_usd + %s, 0),"
        " messages_counted = greatest(messages_counted + %s, 0) WHERE session_id = %s",
        (cost, messages, session_id),
    )


def _emit(
    conn: psycopg.Connection,
    sandbox_id: UUID,
    usage: Usage,
    message_id: UUID | None,
    transaction_id: UUID | None,
) -> int:
    if transaction_id is None and message_id is not None:
        row = conn.execute(
            "SELECT transaction_id FROM messages WHERE message_id = %s", (message_id,)
        ).fetchone()
        transaction_id = row[0] if row else None
    return write_event(
        conn,
        sandbox_id,
        "usage.updated",
        transaction_id=transaction_id or uuid.uuid4(),
        origin="system",
        payload=usage.event_payload(),
    )
