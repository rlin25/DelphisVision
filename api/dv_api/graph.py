"""Sandbox graph reads (DV-025): the ``/graph`` snapshot and the ``/decisions/{id}`` detail.

Contract: ``contracts/openapi.yaml`` (``GraphSnapshot``, ``DecisionDetail`` and their parts).

Both reads run in one read-only ``REPEATABLE READ`` transaction, so every row comes from the same
snapshot. ``last_event_id`` is the sandbox's ``event_counter`` in that snapshot: the outbox bumps it
in the same transaction as the change it describes, so the snapshot covers every event up to and
including it and none after it.

No FastAPI here: the routes live in ``dv_api.reads``, and workers may call these directly.
Optional fields the contract does not allow as null are left unset; serve with
``response_model_exclude_unset`` (explicit nulls for nullable fields are kept).
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, Field

from dv_api.outbox import stream_id_for

TeamName = Literal["product", "engineering", "marketing", "finance"]


class Decision(BaseModel):
    decision_id: str
    title: str
    team: TeamName
    status: Literal["active", "superseded", "withdrawn"]
    current_version: int
    owner_id: str | None


class DecisionVersion(BaseModel):
    decision_id: str
    version: int
    kind: Literal["created", "revised", "withdrawn"]
    text: str
    confidence: float | None
    author_id: str | None
    source_message_id: str | None
    source_quote: str | None
    created_at: datetime


class Edge(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    from_: str = Field(alias="from")
    to: str
    kind: Literal["supersedes", "relates"]


class CandidateMatch(BaseModel):
    decision_id: str
    rank: int
    current_version: int = None  # type: ignore[assignment]  # optional, not nullable


class Ghost(BaseModel):
    ghost_id: str
    kind: Literal["new_decision", "revision", "cancellation"]
    target_decision_id: str | None
    base_version: int | None
    message_id: UUID
    proposed_text: str
    proposed_title: str | None
    proposed_team: TeamName | None
    confidence: float
    adversary_challenge: str | None
    candidate_source: Literal["recall", "all_active"] | None
    candidate_matches: list[CandidateMatch] | None
    competing_with: list[str]
    status: Literal[
        "pending", "approved", "rejected", "expired", "lost_to_competing", "target_moved"
    ]
    expires_at: datetime


class GraphSnapshot(BaseModel):
    decisions: list[Decision]
    versions: list[DecisionVersion]
    edges: list[Edge]
    ghosts: list[Ghost]
    last_event_id: str


class EvidenceQuote(BaseModel):
    # Both optional, not nullable: seed quotes have no source message (DV-013 omits the key).
    text: str = None  # type: ignore[assignment]
    source_message_id: str = None  # type: ignore[assignment]


class Evidence(BaseModel):
    version: int
    status: Literal["gathering", "ready", "unavailable"]
    reconciled: bool | None
    quotes: list[EvidenceQuote]
    history: list[dict[str, Any]]
    observation: str | None = None  # Hindsight's current belief once ready (DV-078)


class PersonInvolved(BaseModel):
    person_id: str
    name: str
    role: str
    team: TeamName | None
    involvement: Literal["owner", "author", "stakeholder"]


class DecisionDetail(BaseModel):
    decision: Decision
    versions: list[DecisionVersion]
    evidence: list[Evidence]
    people: list[PersonInvolved]
    related: list[Edge]
    pending_ghosts: list[Ghost]


# Natural order of D-nnn IDs, also past D-999.
_BY_ID = "length(decision_id), decision_id"

_DECISION_COLS = "decision_id, title, team::text, status::text, current_version, owner_id"
_VERSION_COLS = (
    "decision_id, version, kind::text, text, confidence, author_id,"
    " source_message_id::text, source_quote, created_at"
)
_EDGE_COLS = 'from_decision AS "from", to_decision AS to, kind::text'
_GHOST_SQL = (
    "SELECT ghost_id, kind::text, target_decision_id, base_version, message_id, proposed_text,"
    " proposed_title, proposed_team::text, confidence, adversary_challenge, candidate_source,"
    " candidate_matches, status::text, expires_at"
    " FROM ghosts WHERE sandbox_id = %s AND status = 'pending'"
)


@contextmanager
def _snapshot(conn: psycopg.Connection) -> Iterator[None]:
    """One read-only snapshot, or the caller's own transaction if one is already open."""
    fresh = conn.info.transaction_status == TransactionStatus.IDLE
    with conn.transaction():
        if fresh:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        yield


def _rows(conn: psycopg.Connection, query: str, params: tuple[object, ...]) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cur:
        return cur.execute(query, params).fetchall()  # type: ignore[arg-type]


def _ghosts(rows: list[dict[str, Any]], all_pending: list[dict[str, Any]]) -> list[Ghost]:
    """Ghost models; ``competing_with`` names the other pending ghosts on the same target."""
    by_target: dict[str, list[str]] = {}
    for row in all_pending:
        if row["target_decision_id"] is not None:
            by_target.setdefault(row["target_decision_id"], []).append(row["ghost_id"])
    ghosts = []
    for row in rows:
        target = row["target_decision_id"]
        rivals = [g for g in by_target.get(target, []) if g != row["ghost_id"]] if target else []
        ghosts.append(Ghost.model_validate({**row, "competing_with": rivals}))
    return ghosts


def graph_snapshot(conn: psycopg.Connection, sandbox_id: UUID) -> GraphSnapshot:
    """Every decision, version, cross-decision edge and pending ghost of one sandbox.

    Raises LookupError if the sandbox does not exist.
    """
    params = (sandbox_id,)
    with _snapshot(conn):
        counter = conn.execute(
            "SELECT event_counter FROM sandboxes WHERE sandbox_id = %s", params
        ).fetchone()
        if counter is None:
            raise LookupError(f"sandbox {sandbox_id} does not exist")
        decisions = _rows(
            conn,
            f"SELECT {_DECISION_COLS} FROM decisions WHERE sandbox_id = %s ORDER BY {_BY_ID}",
            params,
        )
        versions = _rows(
            conn,
            f"SELECT {_VERSION_COLS} FROM decision_versions WHERE sandbox_id = %s"
            f" ORDER BY {_BY_ID}, version",
            params,
        )
        edges = _rows(
            conn,
            f"SELECT {_EDGE_COLS} FROM decision_edges WHERE sandbox_id = %s"
            " ORDER BY created_at, from_decision, to_decision, kind",
            params,
        )
        ghosts = _rows(conn, f"{_GHOST_SQL} ORDER BY created_at, ghost_id", params)
    return GraphSnapshot(
        decisions=[Decision.model_validate(r) for r in decisions],
        versions=[DecisionVersion.model_validate(r) for r in versions],
        edges=[Edge.model_validate(r) for r in edges],
        ghosts=_ghosts(ghosts, ghosts),
        last_event_id=stream_id_for(int(counter[0])),
    )


def decision_detail(
    conn: psycopg.Connection, sandbox_id: UUID, decision_id: str
) -> DecisionDetail | None:
    """One decision with its versions, evidence (newest first), people, edges and pending ghosts.

    None if the sandbox has no such decision. A version without an evidence row (none is expected:
    seeding and approval both create one) is reported ``unavailable``.
    """
    one = (sandbox_id, decision_id)
    with _snapshot(conn):
        decision = _rows(
            conn,
            f"SELECT {_DECISION_COLS} FROM decisions WHERE sandbox_id = %s AND decision_id = %s",
            one,
        )
        if not decision:
            return None
        versions = _rows(
            conn,
            f"SELECT {_VERSION_COLS} FROM decision_versions"
            " WHERE sandbox_id = %s AND decision_id = %s ORDER BY version",
            one,
        )
        evidence = _rows(
            conn,
            "SELECT v.version, coalesce(e.status::text, 'unavailable') AS status, e.reconciled,"
            " coalesce(e.quotes, '[]') AS quotes, coalesce(e.history, '[]') AS history,"
            " e.observation"
            " FROM decision_versions v LEFT JOIN decision_evidence e USING"
            " (sandbox_id, decision_id, version)"
            " WHERE v.sandbox_id = %s AND v.decision_id = %s ORDER BY v.version DESC",
            one,
        )
        people = _rows(
            conn,
            "SELECT p.person_id, p.name, p.role, p.team::text, dp.involvement"
            " FROM decision_people dp JOIN people p USING (sandbox_id, person_id)"
            " WHERE dp.sandbox_id = %s AND dp.decision_id = %s"
            " ORDER BY array_position(ARRAY['owner', 'author', 'stakeholder'], dp.involvement),"
            " p.name, p.person_id",
            one,
        )
        related = _rows(
            conn,
            f"SELECT {_EDGE_COLS} FROM decision_edges WHERE sandbox_id = %s"
            " AND %s IN (from_decision, to_decision)"
            " ORDER BY created_at, from_decision, to_decision, kind",
            one,
        )
        pending = _rows(conn, f"{_GHOST_SQL} ORDER BY created_at, ghost_id", (sandbox_id,))
    return DecisionDetail(
        decision=Decision.model_validate(decision[0]),
        versions=[DecisionVersion.model_validate(r) for r in versions],
        evidence=[Evidence.model_validate(r) for r in evidence],
        people=[PersonInvolved.model_validate(r) for r in people],
        related=[Edge.model_validate(r) for r in related],
        pending_ghosts=_ghosts(
            [g for g in pending if g["target_decision_id"] == decision_id], pending
        ),
    )
