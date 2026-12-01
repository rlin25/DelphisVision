"""S01 Competing revisions (seed/golden-cases.json ``scenario_cases``). Implemented by DV-040
(steps 1 to 3) and DV-041 (step 4).

Steps:
    1. Message A (author 1): 'Push launch to March 3'
    2. Message B (author 2), within 60 seconds: 'Launch should move to April'
    3. Both become ghosts targeting D-004, each listing the other in competing_with
    4. Approve ghost A

Expect:
    - D-004 is at version 4 with A's text
    - Ghost B is lost_to_competing and a ghost.rejected event with that reason is emitted
      after decision.revised
    - History still shows B as a lost proposal

``propose_competing`` runs steps 1 to 3 through the real worker and returns both ghost IDs, so
the approve half (DV-041) starts from it.
"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from config_values import CONTRACT, ENV
from drift.contract_tools import event_errors

from dv_api.classifier import RecordedModelClient
from dv_api.config import load_config
from dv_api.db.migrate import migrate
from dv_api.graph import graph_snapshot
from dv_api.memory import InMemoryMemoryLayer
from dv_api.outbox import _envelope
from dv_api.review import approve_ghost
from dv_api.seed import load_moment, load_seed
from dv_api.worker.process import WorkerDeps, process_message

REPO = Path(__file__).resolve().parents[2]
SEED = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
CONFIG = load_config(CONTRACT, ENV)
TEXT_A = "Push launch to March 3"
TEXT_B = "Launch should move to April"
STATEMENT_A = "Public launch moved to March 3."
STATEMENT_B = "Public launch moved to April."


def _reply(statement: str, confidence: float) -> dict[str, Any]:
    answer = {
        "label": "revision",
        "target_decision_id": "D-004",
        "confidence": confidence,
        "statement": statement,
        "title": None,
        "team": None,
    }
    return {"text": json.dumps(answer), "tokens_in": 760, "tokens_out": 40}


# Hand-written in the recorded-reply format; no model was called.
CLIENT_FIXTURES = [
    {"message_text": TEXT_A, "reply": _reply(STATEMENT_A, 0.82)},
    {"message_text": TEXT_B, "reply": _reply(STATEMENT_B, 0.76)},
]


@dataclass(frozen=True)
class Proposed:
    sandbox_id: UUID
    ghost_a: str
    ghost_b: str
    message_a: UUID
    message_b: UUID


def _message(conn: psycopg.Connection, sandbox: UUID, author: str, text: str) -> UUID:
    row = conn.execute(
        "INSERT INTO messages (sandbox_id, source, author_id, text, origin, transaction_id)"
        " VALUES (%s, 'sim', %s, %s, 'external', %s) RETURNING message_id",
        (sandbox, author, text, uuid4()),
    ).fetchone()
    assert row is not None
    conn.commit()
    return row[0]


def events(conn: psycopg.Connection, sandbox: UUID) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT seq, type, transaction_id, origin::text, caused_by_visitor, payload, ts"
        " FROM event_log WHERE sandbox_id = %s ORDER BY seq",
        (sandbox,),
    ).fetchall()
    envelopes = [_envelope(sandbox, row) for row in rows]
    for envelope in envelopes:
        assert event_errors(envelope) == []
    return envelopes


def propose_competing(conn: psycopg.Connection) -> Proposed:
    """Steps 1 to 3: seed, then messages A and B through ``process_message``."""
    migrate(conn)
    sandbox = load_seed(conn, SEED, now=load_moment({"SEED_CLOCK": "2026-12-02"})).sandbox_id
    conn.commit()
    worker = WorkerDeps(
        config=CONFIG,
        memory=InMemoryMemoryLayer(),  # no seed bank: candidates fall back to all active
        client=RecordedModelClient(CLIENT_FIXTURES),
    )
    message_a = _message(conn, sandbox, "P-02", TEXT_A)
    message_b = _message(conn, sandbox, "P-03", TEXT_B)
    a = process_message(conn, message_a, worker)
    b = process_message(conn, message_b, worker)
    assert (a.status, b.status) == ("processed", "processed")
    assert a.ghost_id is not None and b.ghost_id is not None
    return Proposed(sandbox, a.ghost_id, b.ghost_id, message_a, message_b)


def test_s01_competing_ghosts_proposed(conn: psycopg.Connection) -> None:
    """Steps 1 to 3: both messages become pending ghosts on D-004, each competing with the other."""
    p = propose_competing(conn)

    rows = conn.execute(
        "SELECT ghost_id, kind::text, target_decision_id, base_version, message_id, proposed_text,"
        " status::text, candidate_source, candidate_matches, resolved_at,"
        " expires_at - created_at FROM ghosts WHERE sandbox_id = %s ORDER BY created_at",
        (p.sandbox_id,),
    ).fetchall()
    assert [r[:7] for r in rows] == [
        (p.ghost_a, "revision", "D-004", 3, p.message_a, STATEMENT_A, "pending"),
        (p.ghost_b, "revision", "D-004", 3, p.message_b, STATEMENT_B, "pending"),
    ]
    for row in rows:
        assert row[7] == "all_active"
        matches = {m["decision_id"]: m for m in row[8]}
        assert matches["D-004"]["current_version"] == 3
        assert sorted(m["rank"] for m in row[8]) == list(range(1, len(row[8]) + 1))
        assert row[9] is None
        assert row[10].total_seconds() == CONFIG.review.ghost_ttl_seconds
    assert p.ghost_a.startswith("gh_") and len(p.ghost_a) == 15

    ghost_events = [e for e in events(conn, p.sandbox_id) if e["type"].startswith("ghost.")]
    assert [
        (e["type"], e["payload"]["ghost_id"], e["payload"]["competing_with"]) for e in ghost_events
    ] == [
        ("ghost.proposed", p.ghost_a, []),
        ("ghost.proposed", p.ghost_b, [p.ghost_a]),
        ("ghost.competing", p.ghost_a, [p.ghost_b]),
        ("ghost.competing", p.ghost_b, [p.ghost_a]),
    ]
    proposed_b = ghost_events[1]
    assert proposed_b["origin"] == "external" and proposed_b["caused_by_visitor"] is False
    assert proposed_b["payload"] | {"expires_at": None, "candidate_matches": None} == {
        "ghost_id": p.ghost_b,
        "kind": "revision",
        "target_decision_id": "D-004",
        "message_id": str(p.message_b),
        "base_version": 3,
        "proposed_text": STATEMENT_B,
        "proposed_title": None,
        "proposed_team": None,
        "confidence": pytest.approx(0.76),
        "competing_with": [p.ghost_a],
        "expires_at": None,
        "candidate_source": "all_active",  # DV-078: how the target was found
        "candidate_matches": None,  # its rows are checked above
    }
    # the message's transaction stamps its events
    txn_b = conn.execute(
        "SELECT transaction_id FROM messages WHERE message_id = %s", (p.message_b,)
    ).fetchone()
    assert txn_b is not None and proposed_b["transaction_id"] == str(txn_b[0])

    # the graph snapshot shows both ghosts competing; D-004 itself has not changed
    snapshot = graph_snapshot(conn, p.sandbox_id)
    competing = {g.ghost_id: g.competing_with for g in snapshot.ghosts}
    assert competing == {p.ghost_a: [p.ghost_b], p.ghost_b: [p.ghost_a]}
    assert conn.execute(
        "SELECT current_version FROM decisions WHERE sandbox_id = %s AND decision_id = 'D-004'",
        (p.sandbox_id,),
    ).fetchone() == (3,)


def test_s01_competing_revisions(conn: psycopg.Connection) -> None:
    """Step 4: approving A revises D-004 to version 4; B loses and stays in history."""
    p = propose_competing(conn)
    before = events(conn, p.sandbox_id)[-1]["version_counter"]
    txn = uuid4()
    conn.commit()  # approve runs its own transaction

    outcome = approve_ghost(conn, p.sandbox_id, p.ghost_a, transaction_id=txn, actor_id="visitor")

    assert (outcome.result, outcome.decision_id, outcome.version) == ("applied", "D-004", 4)
    assert outcome.http_status == 200
    assert conn.execute(
        "SELECT current_version, status::text FROM decisions"
        " WHERE sandbox_id = %s AND decision_id = 'D-004'",
        (p.sandbox_id,),
    ).fetchone() == (4, "active")
    version = conn.execute(
        "SELECT kind::text, text, ghost_id, source_message_id, author_id, source_quote"
        " FROM decision_versions WHERE sandbox_id = %s AND decision_id = 'D-004' AND version = 4",
        (p.sandbox_id,),
    ).fetchone()
    assert version == ("revised", STATEMENT_A, p.ghost_a, p.message_a, "P-02", TEXT_A)
    assert conn.execute(
        "SELECT status::text FROM decision_evidence"
        " WHERE sandbox_id = %s AND decision_id = 'D-004' AND version = 4",
        (p.sandbox_id,),
    ).fetchone() == ("gathering",)

    # History still shows B as a lost proposal: the row stays, resolved by the system.
    rows = conn.execute(
        "SELECT ghost_id, status::text, resolved_by, resolved_at IS NOT NULL FROM ghosts"
        " WHERE sandbox_id = %s ORDER BY created_at",
        (p.sandbox_id,),
    ).fetchall()
    assert rows == [
        (p.ghost_a, "approved", "visitor", True),
        (p.ghost_b, "lost_to_competing", "system", True),
    ]

    # decision.revised first, then ghost.rejected (lost_to_competing) for B; nothing else.
    new = [e for e in events(conn, p.sandbox_id) if e["version_counter"] > before]
    assert [e["type"] for e in new] == ["decision.revised", "ghost.rejected"]
    revised, rejected = new
    assert revised["payload"] == {
        "decision_id": "D-004",
        "version": 4,
        "previous_version": 3,
        "text": STATEMENT_A,
        "ghost_id": p.ghost_a,
        "confidence": pytest.approx(0.82),
        "source_message_id": str(p.message_a),
    }
    assert rejected["payload"] == {"ghost_id": p.ghost_b, "reason": "lost_to_competing"}
    for e in new:  # the visitor's own approval: the UI jumps to the new version
        assert e["transaction_id"] == str(txn)
        assert (e["origin"], e["caused_by_visitor"]) == ("external", True)

    # The graph shows version 4 and no pending ghost.
    snapshot = graph_snapshot(conn, p.sandbox_id)
    assert snapshot.ghosts == []
    assert [v.version for v in snapshot.versions if v.decision_id == "D-004"] == [1, 2, 3, 4]

    # Approving B now is a 409 that reports why; a repeat of A's transaction returns A's result.
    conn.commit()
    late = approve_ghost(conn, p.sandbox_id, p.ghost_b, transaction_id=uuid4(), actor_id="x")
    assert (late.result, late.http_status) == ("lost_to_competing", 409)
    conn.commit()
    again = approve_ghost(conn, p.sandbox_id, p.ghost_a, transaction_id=txn, actor_id="visitor")
    assert again.duplicate and again.body() == outcome.body()
