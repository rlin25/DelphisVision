"""Candidate retrieval: which decisions the classifier may target (DV-030).

Contract: ``contracts/hindsight-adapter.md`` (Rules) and ``contracts/ghost-state-machine.md``
section 1, step b.

Recall proposes decision IDs and Postgres decides: only IDs that are ``active`` in the sandbox
survive, in recall order, and only then is the list cut to ``k``. If recall fails, misses its
deadline or resolves nothing, every active decision (up to ``max_all_active``) is used instead, so
a message never waits on Hindsight or fails because of it.

Whether recall answered is also recorded as ``system.degraded`` in the outbox (state ``slow``,
``down``, or ``ok`` on recovery), only when the state changes. The caller publishes after commit;
the sweeper does it otherwise.
"""

import logging
import queue
import threading
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

import psycopg
from psycopg.pq import TransactionStatus

from dv_api.config import CandidatesConfig
from dv_api.memory import Candidate, MemoryLayer, MemoryLayerError
from dv_api.outbox import write_event

log = logging.getLogger(__name__)

CandidateSource = Literal["recall", "all_active"]
MemoryState = Literal["ok", "slow", "down"]

# `recall_candidates` truncates to the k it is given, before Postgres drops inactive decisions.
# Asking for far more than `k` keeps those from using up the slots; the adapter makes one call
# whatever the number.
_RECALL_POOL = 100

_ACTIVE_SQL = (
    "SELECT d.decision_id, d.title, d.team::text, v.text, d.current_version"
    " FROM decisions d JOIN decision_versions v"
    " ON v.sandbox_id = d.sandbox_id AND v.decision_id = d.decision_id"
    " AND v.version = d.current_version"
    " WHERE d.sandbox_id = %s AND d.status = 'active'"
)


@dataclass(frozen=True)
class ResolvedCandidate:
    decision_id: str
    title: str
    team: str
    text: str  # the current version's statement
    current_version: int
    rank: int  # 1-based position in the list given to the classifier


@dataclass(frozen=True)
class CandidateSet:
    source: CandidateSource
    candidates: tuple[ResolvedCandidate, ...]


def retrieve_candidates(
    conn: psycopg.Connection,
    memory: MemoryLayer,
    sandbox_id: UUID,
    query: str,
    *,
    transaction_id: UUID,
    settings: CandidatesConfig,
) -> CandidateSet:
    """Candidates for one message. ``transaction_id`` is the message's, stamped on any event.

    ``settings`` is the loaded config's ``classifier.candidates``.

    ``conn`` must not be inside a transaction: each database step opens and commits its own.
    Inside one, the transaction would stay open while recall runs, and a ``system.degraded`` write
    would keep the sandbox row locked afterward, blocking approvals until the caller commits, so
    that is an error.
    """
    if conn.info.transaction_status in (TransactionStatus.INTRANS, TransactionStatus.INERROR):
        raise RuntimeError("retrieve_candidates called inside an open transaction; commit first")
    with conn.transaction():
        row = conn.execute(
            "SELECT bank_id FROM sandboxes WHERE sandbox_id = %s", (sandbox_id,)
        ).fetchone()
    if row is None:
        raise LookupError(f"sandbox {sandbox_id} does not exist")

    if settings.mode == "recall":
        recalled, state = _recall(memory, row[0], query, settings.recall_timeout_seconds)
        with conn.transaction():
            _record_memory_state(conn, sandbox_id, state, transaction_id)
            resolved = _resolve(conn, sandbox_id, recalled, settings.k)
        if resolved:
            return CandidateSet("recall", resolved)
        log.info("candidates: recall gave none for sandbox %s; using all active", sandbox_id)

    with conn.transaction():
        return CandidateSet("all_active", _all_active(conn, sandbox_id, settings.max_all_active))


def _recall(
    memory: MemoryLayer, bank_id: str, query: str, timeout: float
) -> tuple[list[Candidate], MemoryState]:
    """Recall under a hard deadline.

    The adapter's own timeout is per attempt and it retries, so one call can outlast the deadline
    several times over. It runs on a daemon thread that is abandoned when the deadline passes and
    ends by itself when the adapter gives up.
    """
    results: queue.SimpleQueue[list[Candidate] | Exception] = queue.SimpleQueue()

    def call() -> None:
        try:
            results.put(memory.recall_candidates(bank_id, query=query, k=_RECALL_POOL))
        except Exception as exc:  # noqa: BLE001 - handed to the waiting thread
            results.put(exc)

    threading.Thread(target=call, name="recall", daemon=True).start()
    try:
        outcome = results.get(timeout=timeout)
    except queue.Empty:
        log.warning("candidates: recall on %s passed its %ss deadline", bank_id, timeout)
        return [], "slow"
    if isinstance(outcome, MemoryLayerError):
        log.warning("candidates: recall on %s failed: %s", bank_id, outcome)
        return [], "slow" if outcome.kind == "timeout" else "down"
    if isinstance(outcome, Exception):
        log.error("candidates: recall on %s raised", bank_id, exc_info=outcome)
        return [], "down"
    return outcome, "ok"


def _resolve(
    conn: psycopg.Connection, sandbox_id: UUID, recalled: list[Candidate], k: int
) -> tuple[ResolvedCandidate, ...]:
    if not recalled:
        return ()
    ordered = [c.decision_id for c in sorted(recalled, key=lambda c: c.rank)]
    rows = conn.execute(
        _ACTIVE_SQL + " AND d.decision_id = ANY(%s)"
        " ORDER BY array_position(%s::text[], d.decision_id) LIMIT %s",
        (sandbox_id, ordered, ordered, k),
    ).fetchall()
    return tuple(ResolvedCandidate(*r, rank=i) for i, r in enumerate(rows, start=1))


def _all_active(
    conn: psycopg.Connection, sandbox_id: UUID, limit: int
) -> tuple[ResolvedCandidate, ...]:
    # No recall ranking exists here: recall was skipped, failed, or named no active decision.
    rows = conn.execute(
        _ACTIVE_SQL + " ORDER BY d.updated_at DESC, d.decision_id LIMIT %s",
        (sandbox_id, limit),
    ).fetchall()
    return tuple(ResolvedCandidate(*r, rank=i) for i, r in enumerate(rows, start=1))


def _record_memory_state(
    conn: psycopg.Connection, sandbox_id: UUID, state: MemoryState, transaction_id: UUID
) -> None:
    record_component_state(conn, sandbox_id, "memory_layer", state, transaction_id)


def record_component_state(
    conn: psycopg.Connection,
    sandbox_id: UUID,
    component: Literal["memory_layer", "model_provider", "queue"],
    state: MemoryState,
    transaction_id: UUID,
) -> None:
    """Write ``system.degraded`` if the state differs from the last one this sandbox was told.

    Runs in the caller's transaction. A sandbox never told anything is taken as ``ok``.
    """
    row = conn.execute(
        "SELECT payload->>'state' FROM event_log"
        " WHERE sandbox_id = %s AND type = 'system.degraded'"
        " AND payload->>'component' = %s"
        " ORDER BY seq DESC LIMIT 1",
        (sandbox_id, component),
    ).fetchone()
    if state != (row[0] if row else "ok"):
        write_event(
            conn,
            sandbox_id,
            "system.degraded",
            transaction_id=transaction_id,
            origin="system",
            payload={"component": component, "state": state},
        )
