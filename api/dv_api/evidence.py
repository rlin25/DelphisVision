"""Evidence worker (DV-066): retain an approved version, watch consolidation, reconcile, emit.

Contract: ``contracts/hindsight-adapter.md`` (Evidence lifecycle, Reconciliation check) and
``contracts/ghost-state-machine.md`` sections 3 ("after commit") and 9.

Approve (DV-041) commits the new version with a ``decision_evidence`` row in ``gathering`` and then
queues ``dv.retain_version``. Nothing here runs before that commit, so the graph never waits on
Hindsight.

* :func:`retain_version` sends the version to the memory layer once and records the retain on the
  evidence row (``hindsight_memory_id``, ``operation_id``), then the watch starts. A
  ``MemoryLayerError`` is retried once; the second failure makes the evidence ``unavailable``
  (and emits ``evidence.unavailable``).
* :func:`watch_evidence` is one non-blocking check: ``evidence_for`` is polled every
  ``hindsight.consolidation.poll_interval_seconds`` (each poll its own task, so no worker sleeps)
  until it reports ``ready``, until ``give_up_seconds`` after the retain, or until it raises
  ``MemoryLayerError`` twice. ``ready`` stores quotes, history and the observation's current
  text (Hindsight's current belief, DV-078), computes ``reconciled`` and emits
  ``evidence.ready {decision_id, version, quotes, reconciled}`` in the same transaction; anything
  else ends ``unavailable`` with ``evidence.unavailable {decision_id, version}`` in the same
  transaction and no retry loop.
* :func:`resume_evidence` is the startup and periodic recovery: it re-queues the retain for
  ``gathering`` rows that were never retained (lost enqueue, crash after commit) and a final watch
  for retained rows whose watch died past its deadline.

Every finishing write is guarded by ``status = 'gathering'``, so a duplicate task changes nothing
and emits nothing. The retain holds the evidence row's lock (``SKIP LOCKED`` for anyone else), so
a version is never retained twice at once.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

import psycopg
import redis
from psycopg.types.json import Jsonb

from dv_api.config import Config
from dv_api.memory import (
    DecisionVersionText,
    Evidence,
    MemoryLayer,
    MemoryLayerError,
    RetainHandle,
)
from dv_api.outbox import publish_sandbox, write_event
from dv_api.review import RETAIN_TASK_NAME
from dv_api.usage import record_retain_estimate

log = logging.getLogger(__name__)

WATCH_TASK_NAME = "dv.watch_evidence"  # (sandbox_id, decision_id, version, errors=0)
RESUME_TASK_NAME = "dv.resume_evidence"  # () at worker start and on the beat

# hindsight-adapter.md: "MemoryLayerError twice" makes the evidence unavailable.
MAX_ERRORS = 2
# An unretained ``gathering`` row this old has lost its retain task (approve queues it right after
# commit); a younger one may still be in the queue.
RETAIN_GRACE_SECONDS = 30.0
# Past ``give_up_seconds`` plus this, a retained row's watch chain is gone; a final watch ends it.
WATCH_GRACE_SECONDS = 30.0

EVIDENCE_EVENT = "evidence.ready"
UNAVAILABLE_EVENT = "evidence.unavailable"
# transaction_id of evidence.ready: stable per version, so the event is traceable to its version.
_TXN_NAMESPACE = uuid.UUID("7d1f3a52-4e0b-4c55-9b0e-3f6a2b8c1d66")

Scheduler = Callable[[str, list[Any], float], None]
"""``(task_name, args, countdown_seconds)``: queue a Celery task (the worker uses ``send_task``)."""

RetainStatus = Literal["retained", "retry", "unavailable", "skipped"]
WatchStatus = Literal["ready", "gathering", "unavailable", "skipped"]


@dataclass(frozen=True)
class WatchOutcome:
    status: WatchStatus
    reconciled: bool | None = None
    event_seq: int | None = None


def marker(decision_id: str, version: int) -> str:
    """``[D-004 v3]``: the prefix the adapter puts on retained content."""
    return f"[{decision_id} v{version}]"


def is_retained(memory_id: str | None, operation_id: str | None) -> bool:
    return memory_id is not None or operation_id is not None


# ------------------------------------------------------------------------------- reconciliation


def reconcile(
    evidence: Evidence, decision_id: str, version: int, source_message_id: str | None
) -> bool:
    """Does the retained memory of this version appear among the observation's sources?

    The signals the ``Evidence`` carries (contract: the reading is left to S6, issue #27):
    this version's ``[D-xxx vN]`` marker in the observation's current text, its history or its
    quotes; or a quote whose source is this version's message. A first version leaves no history
    on the real server, so an observation found for the decision with an empty history counts as
    reconciled for version 1. Anything else (consolidation finished without folding this version
    in) is a disagreement with Postgres.
    """
    tag = marker(decision_id, version)
    texts = [evidence.current_text or ""]
    texts += [h.text for h in evidence.history]
    texts += [q.text for q in evidence.quotes]
    if any(tag in t for t in texts):
        return True
    if source_message_id and any(q.source_message_id == source_message_id for q in evidence.quotes):
        return True
    return version == 1 and not evidence.history and evidence.observation_id is not None


def _quotes_json(evidence: Evidence) -> list[dict[str, str]]:
    return [
        {"text": q.text, "source_message_id": q.source_message_id or ""} for q in evidence.quotes
    ]


def _history_json(evidence: Evidence) -> list[dict[str, Any]]:
    return [
        {"text": h.text, "changed_at": h.changed_at.isoformat() if h.changed_at else None}
        for h in evidence.history
    ]


# ------------------------------------------------------------------------------------- retain

_ROW = (
    "SELECT e.status::text, e.hindsight_memory_id, e.operation_id, e.attempts, s.bank_id,"
    " s.state::text, d.team::text, v.text, v.author_id, v.created_at,"
    " CASE WHEN m.source = 'slack' AND m.slack_ts IS NOT NULL THEN m.slack_ts"
    "      ELSE m.message_id::text END, e.updated_at, now()"
    " FROM decision_evidence e"
    " JOIN sandboxes s ON s.sandbox_id = e.sandbox_id"
    " JOIN decisions d ON d.sandbox_id = e.sandbox_id AND d.decision_id = e.decision_id"
    " JOIN decision_versions v ON v.sandbox_id = e.sandbox_id"
    "  AND v.decision_id = e.decision_id AND v.version = e.version"
    " LEFT JOIN messages m ON m.message_id = v.source_message_id"
    " WHERE e.sandbox_id = %s AND e.decision_id = %s AND e.version = %s"
)


def retain_version(
    conn: psycopg.Connection,
    memory: MemoryLayer,
    config: Config,
    sandbox_id: UUID,
    decision_id: str,
    version: int,
    *,
    schedule: Scheduler,
    redis_client: redis.Redis | None = None,
) -> RetainStatus:
    """``dv.retain_version``: retain one approved version, then start its watch.

    Idempotent: a version that is not ``gathering``, already retained, or being retained by another
    task right now is skipped. ``conn`` must not be inside a transaction.
    """
    args = [str(sandbox_id), decision_id, version]
    with conn.transaction():
        row = conn.execute(_ROW + " FOR UPDATE OF e SKIP LOCKED", args).fetchone()
        if row is None:
            return "skipped"
        status, memory_id, operation_id, attempts, bank_id, state = row[:6]
        team, text, author_id, created_at, source = row[6:11]
        if status != "gathering" or is_retained(memory_id, operation_id) or state != "ready":
            return "skipped"
        v = DecisionVersionText(
            decision_id=decision_id,
            version=version,
            text=text,
            team=team,
            author=author_id or "",
            source_message_id=source or "",
            occurred_at=created_at,
        )
        attempts += 1
        try:
            handle = memory.retain_version(bank_id, v)
        except MemoryLayerError as exc:
            final = attempts >= MAX_ERRORS
            conn.execute(
                "UPDATE decision_evidence SET attempts = %s, updated_at = now()"
                + (", status = 'unavailable'" if final else "")
                + " WHERE sandbox_id = %s AND decision_id = %s AND version = %s",
                (attempts, *args),
            )
            if final:
                _write_unavailable(conn, sandbox_id, decision_id, version)
            log.warning("evidence: retain %s v%s failed (%s)", decision_id, version, exc.kind)
            result: RetainStatus = "unavailable" if final else "retry"
        else:
            # The real server returns no memory ID; the retained content is then found by its
            # marker, which is what the row records, so "retained" stays visible on the row.
            conn.execute(
                "UPDATE decision_evidence SET hindsight_memory_id = %s, operation_id = %s,"
                " attempts = %s, updated_at = now()"
                " WHERE sandbox_id = %s AND decision_id = %s AND version = %s",
                (handle.memory_id or marker(decision_id, version), handle.operation_id, attempts)
                + tuple(args),
            )
            record_retain_estimate(conn, config, sandbox_id=sandbox_id)
            result = "retained"

    poll = config.hindsight.consolidation.poll_interval_seconds
    if result != "retry":
        # usage.updated from the ledger row, or evidence.unavailable
        _publish(conn, redis_client, sandbox_id)
    if result == "retained":
        schedule(WATCH_TASK_NAME, [*args, 0], poll)
    elif result == "retry":
        schedule(RETAIN_TASK_NAME, args, poll)
    return result


# -------------------------------------------------------------------------------------- watch


def watch_evidence(
    conn: psycopg.Connection,
    memory: MemoryLayer,
    config: Config,
    sandbox_id: UUID,
    decision_id: str,
    version: int,
    *,
    errors: int = 0,
    schedule: Scheduler,
    redis_client: redis.Redis | None = None,
) -> WatchOutcome:
    """``dv.watch_evidence``: one consolidation check; queues the next one while still gathering.

    ``errors`` counts the ``MemoryLayerError``s of earlier checks. ``conn`` must not be inside a
    transaction.
    """
    args = [str(sandbox_id), decision_id, version]
    with conn.transaction():
        row = conn.execute(_ROW, args).fetchone()
    if row is None:
        return WatchOutcome("skipped")
    status, memory_id, operation_id, _, bank_id, state = row[:6]
    # updated_at is set by the retain and not touched by checks, so it is the watch's start.
    source, retained_at, now = row[10], row[11], row[12]
    if status != "gathering" or not is_retained(memory_id, operation_id) or state != "ready":
        return WatchOutcome("skipped")
    expired = (now - retained_at).total_seconds() >= config.hindsight.consolidation.give_up_seconds

    handle = RetainHandle(
        memory_id=None if memory_id == marker(decision_id, version) else memory_id,
        operation_id=operation_id,
        decision_id=decision_id,
        version=version,
    )
    try:
        evidence = memory.evidence_for(bank_id, handle)
    except MemoryLayerError as exc:
        errors += 1
        log.warning("evidence: check %s v%s failed (%s)", decision_id, version, exc.kind)
        if errors >= MAX_ERRORS or expired:
            return _finish_unavailable(conn, redis_client, sandbox_id, args)
        schedule(
            WATCH_TASK_NAME, [*args, errors], config.hindsight.consolidation.poll_interval_seconds
        )
        return WatchOutcome("gathering")

    if evidence.status == "ready":
        return _finish_ready(conn, redis_client, sandbox_id, args, evidence, source)
    if evidence.status == "unavailable" or expired:
        return _finish_unavailable(conn, redis_client, sandbox_id, args)
    schedule(WATCH_TASK_NAME, [*args, errors], config.hindsight.consolidation.poll_interval_seconds)
    return WatchOutcome("gathering")


def _finish_ready(
    conn: psycopg.Connection,
    r: redis.Redis | None,
    sandbox_id: UUID,
    args: list[Any],
    evidence: Evidence,
    source: str | None,
) -> WatchOutcome:
    decision_id, version = args[1], args[2]
    reconciled = reconcile(evidence, decision_id, version, source)
    quotes = _quotes_json(evidence)
    with conn.transaction():
        done = conn.execute(
            "UPDATE decision_evidence SET status = 'ready', quotes = %s, history = %s,"
            " observation = %s, reconciled = %s, updated_at = now()"
            " WHERE sandbox_id = %s AND decision_id = %s AND version = %s"
            " AND status = 'gathering' RETURNING 1",
            (
                Jsonb(quotes),
                Jsonb(_history_json(evidence)),
                evidence.current_text or None,
                reconciled,
                *args,
            ),
        ).fetchone()
        if done is None:
            return WatchOutcome("skipped")
        seq = write_event(
            conn,
            sandbox_id,
            EVIDENCE_EVENT,
            transaction_id=_txn(sandbox_id, decision_id, version),
            origin="system",
            payload={
                "decision_id": decision_id,
                "version": version,
                "quotes": quotes,
                "reconciled": reconciled,
            },
        )
    if not reconciled:
        log.warning("evidence: %s v%s ready but not reconciled with Postgres", decision_id, version)
    _publish(conn, r, sandbox_id)
    return WatchOutcome("ready", reconciled, seq)


def _finish_unavailable(
    conn: psycopg.Connection, r: redis.Redis | None, sandbox_id: UUID, args: list[Any]
) -> WatchOutcome:
    with conn.transaction():
        done = conn.execute(
            "UPDATE decision_evidence SET status = 'unavailable', updated_at = now()"
            " WHERE sandbox_id = %s AND decision_id = %s AND version = %s"
            " AND status = 'gathering' RETURNING 1",
            args,
        ).fetchone()
        if done is None:
            return WatchOutcome("skipped")
        seq = _write_unavailable(conn, sandbox_id, args[1], args[2])
    log.warning("evidence: %s v%s unavailable", args[1], args[2])
    _publish(conn, r, sandbox_id)
    return WatchOutcome("unavailable", event_seq=seq)


def _txn(sandbox_id: UUID, decision_id: str, version: int) -> UUID:
    return uuid.uuid5(_TXN_NAMESPACE, f"{sandbox_id}:{decision_id}:{version}")


def _write_unavailable(
    conn: psycopg.Connection, sandbox_id: UUID, decision_id: str, version: int
) -> int:
    """``evidence.unavailable``: the panel leaves "gathering" live, not on the next refetch."""
    return write_event(
        conn,
        sandbox_id,
        UNAVAILABLE_EVENT,
        transaction_id=_txn(sandbox_id, decision_id, version),
        origin="system",
        payload={"decision_id": decision_id, "version": version},
    )


def _publish(conn: psycopg.Connection, r: redis.Redis | None, sandbox_id: UUID) -> None:
    if r is None:
        return  # the outbox sweeper publishes
    try:
        publish_sandbox(conn, r, sandbox_id)
    except (redis.RedisError, psycopg.Error):
        log.exception("evidence: publish failed for %s; the sweeper retries", sandbox_id)


# ------------------------------------------------------------------------------------- resume


@dataclass(frozen=True)
class ResumeResult:
    retains: list[tuple[str, str, int]]
    watches: list[tuple[str, str, int]]


def resume_evidence(
    conn: psycopg.Connection,
    config: Config,
    *,
    schedule: Scheduler,
    retain_grace_seconds: float = RETAIN_GRACE_SECONDS,
    watch_grace_seconds: float = WATCH_GRACE_SECONDS,
) -> ResumeResult:
    """Re-queue the retain of never-retained ``gathering`` rows and a final watch for retained rows
    whose watch outlived ``give_up_seconds``. Queuing twice is harmless (see the module doc)."""
    give_up = config.hindsight.consolidation.give_up_seconds
    with conn.transaction():
        rows = conn.execute(
            "SELECT e.sandbox_id, e.decision_id, e.version,"
            " (e.hindsight_memory_id IS NOT NULL OR e.operation_id IS NOT NULL)"
            " FROM decision_evidence e JOIN sandboxes s ON s.sandbox_id = e.sandbox_id"
            " WHERE e.status = 'gathering' AND s.state = 'ready' AND ("
            "  (e.hindsight_memory_id IS NULL AND e.operation_id IS NULL"
            "   AND e.updated_at < now() - %s * interval '1 second')"
            "  OR ((e.hindsight_memory_id IS NOT NULL OR e.operation_id IS NOT NULL)"
            "   AND e.updated_at < now() - %s * interval '1 second'))"
            " ORDER BY e.updated_at",
            (retain_grace_seconds, give_up + watch_grace_seconds),
        ).fetchall()
    retains, watches = [], []
    for sandbox_id, decision_id, version, retained in rows:
        key = (str(sandbox_id), decision_id, int(version))
        try:
            if retained:
                schedule(WATCH_TASK_NAME, [*key, 0], 0)
                watches.append(key)
            else:
                schedule(RETAIN_TASK_NAME, list(key), 0)
                retains.append(key)
        except Exception:
            log.exception("evidence: resume enqueue failed for %s; next sweep retries", key)
    if retains or watches:
        log.info("evidence: resumed %d retains, %d watches", len(retains), len(watches))
    return ResumeResult(retains, watches)
