"""Ghosts: creation, base version capture and competing groups (DV-040).

Contract: ``contracts/ghost-state-machine.md`` section 2 (and section 1 step g), the
``GhostPayload`` of ``contracts/events.schema.json``, table ``ghosts`` of ``schema.sql``.

Everything here runs in the caller's open transaction and writes its events through
:func:`dv_api.outbox.write_event`, so a ghost and its events commit or roll back together.

* :func:`lock_sandbox` serializes the writers of one sandbox's ghosts. It takes the same row lock
  ``next_event_seq`` takes, so it adds no new lock order: the worker takes it before the pending
  cap check (step f) and the competing-group read, and approve (section 3) reaches it only after
  its ghost and decision locks, as it always did through the outbox.
* :func:`create_ghost` is step g: inserts the ``pending`` ghost with ``base_version`` read from the
  target right now, writes ``ghost.proposed`` and, when the target already had pending ghosts,
  ``ghost.competing`` for every member of the group.
* :func:`pending_group` and :func:`emit_group_shrink` are the competing-group helpers the approve,
  reject and expiry paths (DV-041, DV-042) call after resolving a ghost.

Competition is computed, never stored: the pending ``revision``/``cancellation`` ghosts with the
same ``target_decision_id``. A ``new_decision`` ghost never competes.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from dv_api.candidates import CandidateSet
from dv_api.outbox import write_event

GhostKind = Literal["new_decision", "revision", "cancellation"]
Origin = Literal["external", "system"]

# schema.sql ghosts: proposed_text 1..400, proposed_title <= 80.
MAX_PROPOSED_TEXT = 400
MAX_PROPOSED_TITLE = 80

_GHOST_COLS = (
    "ghost_id, kind::text, target_decision_id, message_id, base_version, proposed_text,"
    " proposed_title, proposed_team::text, confidence, expires_at, candidate_source,"
    " candidate_matches"
)


@dataclass(frozen=True)
class Proposal:
    """What a ghost proposes; built from the classifier result by the worker."""

    kind: GhostKind
    proposed_text: str
    confidence: float
    target_decision_id: str | None = None  # revision and cancellation only
    proposed_title: str | None = None  # new_decision only
    proposed_team: str | None = None  # new_decision only


def new_ghost_id() -> str:
    """``gh_`` plus 12 URL-safe characters (schema.sql ``ghosts.ghost_id``)."""
    return "gh_" + secrets.token_urlsafe(9)


def lock_sandbox(conn: psycopg.Connection, sandbox_id: UUID) -> None:
    """Hold the sandbox row lock until the caller's transaction ends (see the module docstring)."""
    conn.execute(
        "SELECT 1 FROM sandboxes WHERE sandbox_id = %s FOR NO KEY UPDATE", (sandbox_id,)
    ).fetchone()


def count_pending(conn: psycopg.Connection, sandbox_id: UUID) -> int:
    """Pending ghosts of the sandbox, for ``review.max_pending_ghosts_per_sandbox`` (step f)."""
    row = conn.execute(
        "SELECT count(*) FROM ghosts WHERE sandbox_id = %s AND status = 'pending'", (sandbox_id,)
    ).fetchone()
    return int(row[0]) if row else 0


def candidate_matches(candidates: CandidateSet) -> list[dict[str, Any]]:
    """``ghosts.candidate_matches``: the candidates as given to the classifier, in rank order."""
    return [
        {"decision_id": c.decision_id, "rank": c.rank, "current_version": c.current_version}
        for c in candidates.candidates
    ]


def create_ghost(
    conn: psycopg.Connection,
    sandbox_id: UUID,
    message_id: UUID,
    proposal: Proposal,
    *,
    ttl_seconds: int,
    transaction_id: UUID,
    origin: Origin = "external",
    candidates: CandidateSet | None = None,
    ghost_id: str | None = None,
) -> str | None:
    """Insert a ``pending`` ghost and write ``ghost.proposed`` (and ``ghost.competing``).

    ``base_version`` is the target's ``current_version`` read in this statement, ``expires_at`` is
    ``now() + ttl_seconds``. Returns the ghost ID, or None when a revision's or cancellation's
    target is gone or no longer active (it moved between the target check and this insert).
    """
    lock_sandbox(conn, sandbox_id)
    ghost_id = ghost_id or new_ghost_id()
    competing = proposal.kind != "new_decision"
    with conn.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            "INSERT INTO ghosts (ghost_id, sandbox_id, kind, target_decision_id, base_version,"
            " message_id, proposed_text, proposed_title, proposed_team, confidence,"
            " candidate_source, candidate_matches, expires_at)"
            " SELECT %(gid)s, %(sbx)s, %(kind)s, %(target)s, d.current_version, %(msg)s, %(text)s,"
            " %(title)s, %(team)s, %(conf)s, %(source)s, %(matches)s,"
            " now() + make_interval(secs => %(ttl)s)"
            " FROM (SELECT NULL) AS one"
            " LEFT JOIN decisions d ON d.sandbox_id = %(sbx)s AND d.decision_id = %(target)s"
            " AND d.status = 'active'"
            " WHERE %(target)s::text IS NULL OR d.decision_id IS NOT NULL"
            f" RETURNING {_GHOST_COLS}",
            {
                "gid": ghost_id,
                "sbx": sandbox_id,
                "kind": proposal.kind,
                "target": proposal.target_decision_id if competing else None,
                "msg": message_id,
                "text": proposal.proposed_text,
                "title": proposal.proposed_title if not competing else None,
                "team": proposal.proposed_team if not competing else None,
                "conf": proposal.confidence,
                "source": candidates.source if candidates else None,
                "matches": Jsonb(candidate_matches(candidates)) if candidates else None,
                "ttl": ttl_seconds,
            },
        ).fetchone()
    if row is None:
        return None

    group = pending_group(conn, sandbox_id, row["target_decision_id"]) if competing else []
    rivals = [g for g in group if g["ghost_id"] != ghost_id]
    write_event(
        conn,
        sandbox_id,
        "ghost.proposed",
        transaction_id=transaction_id,
        origin=origin,
        payload=ghost_payload(row, [g["ghost_id"] for g in rivals]),
    )
    if rivals:
        emit_competing(conn, sandbox_id, group, transaction_id=transaction_id, origin=origin)
    return ghost_id


def pending_group(
    conn: psycopg.Connection, sandbox_id: UUID, target_decision_id: str | None
) -> list[dict[str, Any]]:
    """The pending ``revision``/``cancellation`` ghosts on one target, oldest first."""
    if target_decision_id is None:
        return []
    with conn.cursor(row_factory=dict_row) as cur:
        return cur.execute(
            f"SELECT {_GHOST_COLS} FROM ghosts WHERE sandbox_id = %s"
            " AND target_decision_id = %s AND status = 'pending'"
            " AND kind IN ('revision', 'cancellation') ORDER BY created_at, ghost_id",
            (sandbox_id, target_decision_id),
        ).fetchall()


def emit_competing(
    conn: psycopg.Connection,
    sandbox_id: UUID,
    group: list[dict[str, Any]],
    *,
    transaction_id: UUID,
    origin: Origin,
) -> list[int]:
    """``ghost.competing`` for every ghost of ``group``, each listing the others."""
    ids = [g["ghost_id"] for g in group]
    return [
        write_event(
            conn,
            sandbox_id,
            "ghost.competing",
            transaction_id=transaction_id,
            origin=origin,
            payload=ghost_payload(g, [i for i in ids if i != g["ghost_id"]]),
        )
        for g in group
    ]


def emit_group_shrink(
    conn: psycopg.Connection,
    sandbox_id: UUID,
    target_decision_id: str | None,
    *,
    transaction_id: UUID,
    origin: Origin,
) -> int | None:
    """After a ghost on ``target_decision_id`` left ``pending``: if exactly one pending ghost is
    left on that target, write ``ghost.competing`` for it with an empty ``competing_with``.

    For reject and expiry (DV-042) and for any approve path that leaves a survivor. Call it only
    when the resolved ghost was part of a group (two or more pending before it resolved); returns
    the event's ``seq``, or None when nothing was written.
    """
    group = pending_group(conn, sandbox_id, target_decision_id)
    if len(group) != 1:
        return None
    return emit_competing(conn, sandbox_id, group, transaction_id=transaction_id, origin=origin)[0]


def ghost_payload(row: dict[str, Any], competing_with: list[str]) -> dict[str, Any]:
    """The ``GhostPayload`` of ``events.schema.json`` for a ghost row (``_GHOST_COLS``)."""
    expires: datetime = row["expires_at"]
    payload: dict[str, Any] = {
        "ghost_id": row["ghost_id"],
        "kind": row["kind"],
        "target_decision_id": row["target_decision_id"],
        "message_id": str(row["message_id"]),
        "base_version": row["base_version"],
        "proposed_text": row["proposed_text"],
        "proposed_title": row["proposed_title"],
        "proposed_team": row["proposed_team"],
        "confidence": float(row["confidence"]),
        "competing_with": competing_with,
        "expires_at": expires.isoformat(),
    }
    # How the target was found (DV-078): the UI's "Hindsight matched ..." line. Only when the row
    # carries the columns, so a caller with a narrower row never blanks what the client knows.
    for key in ("candidate_source", "candidate_matches"):
        if key in row:
            payload[key] = row[key]
    return payload
