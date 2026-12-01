"""S08 New decision approval (seed/golden-cases.json ``scenario_cases``). Implemented by DV-041.

Steps:
    1. G17 becomes a ghost
    2. Approve it

Expect:
    - Decision D-026 created at version 1
    - decision.created event with title and team
    - sandboxes.decision_seq is 26
"""

from uuid import uuid4

import psycopg
import pytest

from dv_api.graph import decision_detail
from dv_api.review import approve_ghost
from scenarios.review_tools import CASES, event_counter, events_after, golden_ghost, seeded


def test_s08_new_decision_approval(conn: psycopg.Connection) -> None:
    sandbox = seeded(conn)
    ghost, message = golden_ghost(conn, sandbox, "G17")
    before = event_counter(conn, sandbox)
    expected = CASES["G17"]["example_output"]

    outcome = approve_ghost(conn, sandbox, ghost, transaction_id=uuid4(), actor_id="visitor")

    assert (outcome.result, outcome.decision_id, outcome.version) == ("applied", "D-026", 1)
    assert conn.execute(
        "SELECT title, team::text, status::text, current_version, owner_id FROM decisions"
        " WHERE sandbox_id = %s AND decision_id = 'D-026'",
        (sandbox,),
    ).fetchone() == (expected["title"], expected["team"], "active", 1, None)
    assert conn.execute(
        "SELECT decision_seq FROM sandboxes WHERE sandbox_id = %s", (sandbox,)
    ).fetchone() == (26,)
    conn.commit()

    detail = decision_detail(conn, sandbox, "D-026")
    assert detail is not None
    assert [(v.version, v.kind, v.text, v.confidence) for v in detail.versions] == [
        (1, "created", expected["statement"], pytest.approx(expected["confidence"]))
    ]
    assert [(e.version, e.status) for e in detail.evidence] == [(1, "gathering")]

    new = events_after(conn, sandbox, before)
    assert [e["type"] for e in new] == ["decision.created"]
    assert new[0]["payload"] == {
        "decision_id": "D-026",
        "title": "Referral program",
        "team": "marketing",
        "version": 1,
        "owner": None,
        "source_message_id": str(message),
        "ghost_id": ghost,
        "text": expected["statement"],
    }
    assert new[0]["caused_by_visitor"] is True


def test_new_decision_by_a_known_person_takes_their_team_when_none_was_given(
    conn: psycopg.Connection,
) -> None:
    """The classifier may leave ``team`` null for a new decision; the author's team fills it."""
    sandbox = seeded(conn)
    ghost, _ = golden_ghost(conn, sandbox, "G17", author="P-02")
    conn.execute("UPDATE ghosts SET proposed_team = NULL WHERE ghost_id = %s", (ghost,))
    person = conn.execute(
        "SELECT team::text FROM people WHERE sandbox_id = %s AND person_id = 'P-02'", (sandbox,)
    ).fetchone()
    assert person is not None
    conn.commit()

    outcome = approve_ghost(conn, sandbox, ghost, transaction_id=uuid4(), actor_id="P-02")

    assert conn.execute(
        "SELECT team::text, owner_id FROM decisions WHERE sandbox_id = %s AND decision_id = %s",
        (sandbox, outcome.decision_id),
    ).fetchone() == (person[0] or "product", "P-02")
    assert conn.execute(
        "SELECT involvement FROM decision_people WHERE sandbox_id = %s AND decision_id = %s",
        (sandbox, outcome.decision_id),
    ).fetchall() == [("owner",)]
