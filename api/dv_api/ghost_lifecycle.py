"""Reject, expiry and the shared review preamble (DV-042).

Contract: ``contracts/ghost-state-machine.md`` sections 2 to 5, ``GhostResolvedPayload`` of
``contracts/events.schema.json``, tables ``ghosts`` and ``review_actions`` of ``schema.sql``.

* :func:`claim_review` is steps 1 and 2 of every review (approve and reject): the idempotency
  insert on ``review_actions`` and the ghost lock with its status and expiry checks. It returns
  either a finished :class:`ReviewOutcome` (duplicate, conflict, expired) or the locked ghost row
  for the caller to act on. :func:`finish_review` stores the result on the ``review_actions`` row.
* :func:`reject_ghost` is section 4: the whole reject, built from those two.
* :func:`expire_ghosts` is section 5: the periodic sweep (Celery beat task ``dv.expire_ghosts``).

Lock order is the one of section 3: ghost row, then decision row, then sandbox row (the sandbox
row is taken by :func:`dv_api.outbox.write_event` through ``next_event_seq``). Reject never touches
a decision. The ghost is locked ``FOR NO KEY UPDATE``: the ``review_actions`` insert before it
takes ``FOR KEY SHARE`` on the same row through its foreign key, and ``FOR UPDATE`` would conflict
with another review's key-share lock, so two simultaneous reviews of one ghost could deadlock.

A ghost that leaves ``pending`` for any reason here writes its ``ghost.rejected`` or
``ghost.expired`` event and then applies the competing-group shrink rule
(:func:`dv_api.ghosts.emit_group_shrink`). Every function runs in a transaction of its own when
``conn`` is idle and in a savepoint when the caller already has one open; the caller publishes the
outbox (:func:`dv_api.outbox.publish_sandbox`) after its commit.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row

from dv_api.ghosts import Origin, emit_group_shrink
from dv_api.outbox import write_event

log = logging.getLogger(__name__)

ReviewAction = Literal["approve", "reject"]
# review_actions.result once a review is finished (schema.sql); 'pending' only inside the txn.
ReviewResult = Literal["applied", "conflict", "expired"]
ResolvedReason = Literal["rejected", "expired_never_reviewed", "lost_to_competing", "target_moved"]

SYSTEM_ACTOR = "system"

_GHOST_LOCK_SQL = (
    "SELECT ghost_id, kind::text, target_decision_id, base_version, status::text,"
    " expires_at, expires_at <= now() AS is_expired"
    " FROM ghosts WHERE sandbox_id = %s AND ghost_id = %s FOR NO KEY UPDATE"
)


class GhostNotFound(LookupError):
    """No ghost with this ID in this sandbox (HTTP 404)."""


@dataclass(frozen=True)
class ReviewOutcome:
    """What a review did; the review endpoint (DV-043) turns it into its HTTP reply.

    ``result`` is ``applied`` (200), ``conflict`` (409: the ghost was no longer pending) or
    ``expired`` (409: its ``expires_at`` had passed; it is now ``expired``). ``duplicate`` is True
    when ``transaction_id`` was seen before: nothing was done and ``result`` is the stored one of
    the first request. ``ghost_status`` is the ghost's status after this call. ``seqs`` are the
    outbox rows this call wrote (empty for a duplicate).
    """

    ghost_id: str
    action: ReviewAction
    result: ReviewResult
    ghost_status: str
    duplicate: bool = False
    seqs: list[int] = field(default_factory=list)

    @property
    def http_status(self) -> int:
        return 200 if self.result == "applied" else 409


@dataclass(frozen=True)
class ClaimedReview:
    """A review that passed steps 1 and 2: its ``review_actions`` row and the locked ghost."""

    review_id: int
    ghost: dict[str, Any]


def claim_review(
    conn: psycopg.Connection,
    sandbox_id: UUID,
    ghost_id: str,
    *,
    action: ReviewAction,
    transaction_id: UUID,
    origin: Origin,
    actor_id: str,
) -> ClaimedReview | ReviewOutcome:
    """Steps 1 and 2 of section 3, shared by approve and reject. Call it in an open transaction.

    Returns a :class:`ReviewOutcome` when the review ends here: a repeated ``transaction_id``
    (the first result, ``duplicate=True``), a ghost no longer ``pending`` (``conflict``) or one
    past ``expires_at`` (``expired``: the ghost is set ``expired`` with ``ghost.expired`` and the
    group shrink, exactly as the sweep would). Otherwise returns the :class:`ClaimedReview` with the
    ghost row locked; the caller acts and then calls :func:`finish_review` with ``applied``.
    Raises :class:`GhostNotFound` when the sandbox has no such ghost.
    """
    exists = conn.execute(
        "SELECT 1 FROM ghosts WHERE sandbox_id = %s AND ghost_id = %s", (sandbox_id, ghost_id)
    ).fetchone()
    if exists is None:
        raise GhostNotFound(f"ghost {ghost_id} not found in sandbox {sandbox_id}")

    inserted = conn.execute(
        "INSERT INTO review_actions (sandbox_id, ghost_id, transaction_id, action, actor_id,"
        " origin, result) VALUES (%s, %s, %s, %s, %s, %s, 'pending')"
        " ON CONFLICT (sandbox_id, transaction_id) DO NOTHING RETURNING id",
        (sandbox_id, ghost_id, transaction_id, action, actor_id, origin),
    ).fetchone()
    if inserted is None:
        return _stored_outcome(conn, sandbox_id, transaction_id)
    review_id = int(inserted[0])

    with conn.cursor(row_factory=dict_row) as cur:
        ghost = cur.execute(_GHOST_LOCK_SQL, (sandbox_id, ghost_id)).fetchone()
    assert ghost is not None  # ghosts are only removed with their sandbox

    if ghost["status"] != "pending":
        finish_review(conn, review_id, "conflict")
        return ReviewOutcome(ghost_id, action, "conflict", ghost["status"])
    if ghost["is_expired"]:
        seqs = _resolve(
            conn,
            sandbox_id,
            ghost,
            status="expired",
            reason="expired_never_reviewed",
            resolved_by=SYSTEM_ACTOR,
            transaction_id=transaction_id,
            origin=origin,
        )
        finish_review(conn, review_id, "expired")
        return ReviewOutcome(ghost_id, action, "expired", "expired", seqs=seqs)
    return ClaimedReview(review_id, ghost)


def finish_review(conn: psycopg.Connection, review_id: int, result: ReviewResult) -> None:
    """Store the final ``result`` on the ``review_actions`` row (step 6)."""
    conn.execute("UPDATE review_actions SET result = %s WHERE id = %s", (result, review_id))


def reject_ghost(
    conn: psycopg.Connection,
    sandbox_id: UUID,
    ghost_id: str,
    *,
    transaction_id: UUID,
    origin: Origin,
    actor_id: str,
) -> ReviewOutcome:
    """Section 4: reject a pending ghost. Idempotent on ``transaction_id``.

    The ghost becomes ``rejected`` (``resolved_by = actor_id``), ``ghost.rejected`` with reason
    ``rejected`` is written, and when its competing group falls back to one pending ghost the
    survivor gets ``ghost.competing`` with an empty ``competing_with``. The graph never changes.
    Commits when ``conn`` was idle; inside an open transaction it uses a savepoint and the caller
    commits. Raises :class:`GhostNotFound` (404).
    """
    with conn.transaction():
        claimed = claim_review(
            conn,
            sandbox_id,
            ghost_id,
            action="reject",
            transaction_id=transaction_id,
            origin=origin,
            actor_id=actor_id,
        )
        if isinstance(claimed, ReviewOutcome):
            return claimed
        seqs = _resolve(
            conn,
            sandbox_id,
            claimed.ghost,
            status="rejected",
            reason="rejected",
            resolved_by=actor_id,
            transaction_id=transaction_id,
            origin=origin,
        )
        finish_review(conn, claimed.review_id, "applied")
    return ReviewOutcome(ghost_id, "reject", "applied", "rejected", seqs=seqs)


def expire_ghosts(conn: psycopg.Connection, now: datetime | None = None) -> int:
    """Section 5: expire every pending ghost whose ``expires_at`` is at or before ``now``.

    ``now`` defaults to the database clock; tests pass a later moment to advance the clock. Each
    sandbox is handled in its own transaction (a savepoint if the caller has one open): its ghosts
    become ``expired`` (``resolved_by = 'system'``, recorded as expired, never reviewed), each
    writes ``ghost.expired`` with reason ``expired_never_reviewed``, and every competing group that
    falls back to one pending ghost gets ``ghost.competing`` with an empty list. Events carry
    ``origin = system`` and one fresh ``transaction_id`` per sandbox. Returns how many expired.
    """
    params = {"now": now}
    cutoff = "COALESCE(%(now)s::timestamptz, now())"
    with conn.transaction():
        sandboxes = [
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT sandbox_id FROM ghosts"
                f" WHERE status = 'pending' AND expires_at <= {cutoff}",
                params,
            )
        ]
    expired = 0
    for sandbox_id in sandboxes:
        with conn.transaction():
            # Locks this sandbox's expired ghosts first, then write_event takes the sandbox row.
            # A ghost locked by a review is waited for and re-checked: approved or rejected ones
            # drop out of the WHERE.
            with conn.cursor(row_factory=dict_row) as cur:
                rows = cur.execute(
                    "UPDATE ghosts SET status = 'expired', resolved_by = %(by)s,"
                    f" resolved_at = {cutoff}"
                    " WHERE sandbox_id = %(sbx)s AND status = 'pending'"
                    f" AND expires_at <= {cutoff}"
                    " RETURNING ghost_id, target_decision_id, created_at",
                    {**params, "sbx": sandbox_id, "by": SYSTEM_ACTOR},
                ).fetchall()
            rows.sort(key=lambda r: (r["created_at"], r["ghost_id"]))
            txn = uuid4()
            for row in rows:
                _resolved_event(conn, sandbox_id, row["ghost_id"], "expired_never_reviewed", txn)
            targets = dict.fromkeys(
                r["target_decision_id"] for r in rows if r["target_decision_id"]
            )
            for target in targets:
                emit_group_shrink(conn, sandbox_id, target, transaction_id=txn, origin="system")
        expired += len(rows)
    if expired:
        log.info("ghost expiry: %d ghost(s) expired in %d sandbox(es)", expired, len(sandboxes))
    return expired


def _resolve(
    conn: psycopg.Connection,
    sandbox_id: UUID,
    ghost: dict[str, Any],
    *,
    status: Literal["rejected", "expired"],
    reason: ResolvedReason,
    resolved_by: str,
    transaction_id: UUID,
    origin: Origin,
) -> list[int]:
    """Move one locked pending ghost to ``status`` and write its events (and the group shrink)."""
    conn.execute(
        "UPDATE ghosts SET status = %s, resolved_at = now(), resolved_by = %s"
        " WHERE sandbox_id = %s AND ghost_id = %s",
        (status, resolved_by, sandbox_id, ghost["ghost_id"]),
    )
    event = "ghost.expired" if status == "expired" else "ghost.rejected"
    seqs = [
        write_event(
            conn,
            sandbox_id,
            event,
            transaction_id=transaction_id,
            origin=origin,
            payload={"ghost_id": ghost["ghost_id"], "reason": reason},
        )
    ]
    shrink = emit_group_shrink(
        conn,
        sandbox_id,
        ghost["target_decision_id"],
        transaction_id=transaction_id,
        origin=origin,
    )
    if shrink is not None:
        seqs.append(shrink)
    return seqs


def _resolved_event(
    conn: psycopg.Connection, sandbox_id: UUID, ghost_id: str, reason: ResolvedReason, txn: UUID
) -> int:
    event = "ghost.expired" if reason == "expired_never_reviewed" else "ghost.rejected"
    return write_event(
        conn,
        sandbox_id,
        event,
        transaction_id=txn,
        origin="system",
        payload={"ghost_id": ghost_id, "reason": reason},
    )


def _stored_outcome(
    conn: psycopg.Connection, sandbox_id: UUID, transaction_id: UUID
) -> ReviewOutcome:
    """The first result of a repeated ``transaction_id`` (the first request has committed)."""
    row = conn.execute(
        "SELECT r.ghost_id, r.action, r.result, g.status::text FROM review_actions r"
        " JOIN ghosts g ON g.ghost_id = r.ghost_id"
        " WHERE r.sandbox_id = %s AND r.transaction_id = %s",
        (sandbox_id, transaction_id),
    ).fetchone()
    assert row is not None
    ghost_id, action, result, status = row
    return ReviewOutcome(ghost_id, action, result, status, duplicate=True)
