"""S05 Target moved (seed/golden-cases.json ``scenario_cases``). Implemented by DV-041.

Steps:
    1. Create a ghost against D-004 at base_version 3
    2. Bump D-004 to version 4 directly in the database
    3. Approve the ghost

Expect:
    - 409
    - Ghost status target_moved
    - No new version row
"""

from uuid import uuid4

import psycopg

from dv_api.review import approve_ghost
from scenarios.review_tools import event_counter, events_after, golden_ghost, seeded


def test_s05_target_moved(conn: psycopg.Connection) -> None:
    sandbox = seeded(conn)
    ghost, _ = golden_ghost(conn, sandbox, "G01")  # "push the launch back a month" -> D-004
    assert conn.execute(
        "SELECT base_version FROM ghosts WHERE ghost_id = %s", (ghost,)
    ).fetchone() == (3,)
    conn.execute(
        "UPDATE decisions SET current_version = 4 WHERE sandbox_id = %s AND decision_id = 'D-004'",
        (sandbox,),
    )
    conn.commit()

    def versions() -> int:
        row = conn.execute(
            "SELECT count(*) FROM decision_versions WHERE sandbox_id = %s", (sandbox,)
        ).fetchone()
        assert row is not None
        return int(row[0])

    before_versions = versions()
    before = event_counter(conn, sandbox)
    txn = uuid4()

    outcome = approve_ghost(conn, sandbox, ghost, transaction_id=txn, actor_id="visitor")

    assert (outcome.http_status, outcome.result) == (409, "target_moved")
    assert outcome.body() == {
        "ghost_id": ghost,
        "result": "target_moved",
        "decision_id": None,
        "version": None,
    }
    assert conn.execute(
        "SELECT status::text, resolved_by FROM ghosts WHERE ghost_id = %s", (ghost,)
    ).fetchone() == ("target_moved", "system")
    assert versions() == before_versions
    assert conn.execute(
        "SELECT current_version FROM decisions WHERE sandbox_id = %s AND decision_id = 'D-004'",
        (sandbox,),
    ).fetchone() == (4,)
    assert conn.execute(
        "SELECT action, result FROM review_actions WHERE transaction_id = %s", (txn,)
    ).fetchone() == ("approve", "target_moved")
    new = events_after(conn, sandbox, before)
    assert [(e["type"], e["payload"]) for e in new] == [
        ("ghost.rejected", {"ghost_id": ghost, "reason": "target_moved"})
    ]
