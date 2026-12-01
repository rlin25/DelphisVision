"""S07 Cancellation approval (seed/golden-cases.json ``scenario_cases``). Implemented by DV-041.

Steps:
    1. G14 becomes a ghost
    2. Approve it

Expect:
    - D-020 status withdrawn, version 2 kind withdrawn
    - The node remains in /graph with status withdrawn
    - decision.withdrawn event emitted
"""

from uuid import uuid4

import psycopg

from dv_api.graph import graph_snapshot
from dv_api.review import approve_ghost
from scenarios.review_tools import CASES, event_counter, events_after, golden_ghost, seeded


def test_s07_cancellation_approval(conn: psycopg.Connection) -> None:
    sandbox = seeded(conn)
    ghost, message = golden_ghost(conn, sandbox, "G14")
    assert conn.execute(
        "SELECT kind::text, target_decision_id, base_version FROM ghosts WHERE ghost_id = %s",
        (ghost,),
    ).fetchone() == ("cancellation", "D-020", 1)
    before = event_counter(conn, sandbox)

    outcome = approve_ghost(conn, sandbox, ghost, transaction_id=uuid4(), actor_id="visitor")

    assert (outcome.http_status, outcome.result, outcome.decision_id, outcome.version) == (
        200,
        "applied",
        "D-020",
        2,
    )
    assert conn.execute(
        "SELECT status::text, current_version FROM decisions"
        " WHERE sandbox_id = %s AND decision_id = 'D-020'",
        (sandbox,),
    ).fetchone() == ("withdrawn", 2)
    statement = CASES["G14"]["example_output"]["statement"]
    assert conn.execute(
        "SELECT kind::text, text, ghost_id FROM decision_versions"
        " WHERE sandbox_id = %s AND decision_id = 'D-020' AND version = 2",
        (sandbox,),
    ).fetchone() == ("withdrawn", statement, ghost)

    # The node remains in /graph with status withdrawn, both versions still drawn.
    snapshot = graph_snapshot(conn, sandbox)
    d020 = [d for d in snapshot.decisions if d.decision_id == "D-020"]
    assert [(d.status, d.current_version) for d in d020] == [("withdrawn", 2)]
    assert [(v.version, v.kind) for v in snapshot.versions if v.decision_id == "D-020"] == [
        (1, "created"),
        (2, "withdrawn"),
    ]

    new = events_after(conn, sandbox, before)
    assert [(e["type"], e["payload"], e["caused_by_visitor"]) for e in new] == [
        (
            "decision.withdrawn",
            {
                "decision_id": "D-020",
                "version": 2,
                "ghost_id": ghost,
                "source_message_id": str(message),
            },
            True,
        )
    ]
