"""S04 Simultaneous approvals (seed/golden-cases.json ``scenario_cases``). Implemented by DV-041.

Steps:
    1. Two competing ghosts on D-004
    2. Approve both at the same moment from two clients

Expect:
    - Exactly one succeeds
    - The other returns 409 and ends lost_to_competing
    - D-004 version increased by exactly 1
"""

import threading
import time
from collections.abc import Callable
from uuid import UUID, uuid4

import psycopg
import pytest

from dv_api.review import ReviewOutcome, approve_ghost
from scenarios.review_tools import event_counter, events_after
from scenarios.test_s01_competing_revisions import propose_competing

WAIT = 10.0


def _approve_both(
    db_url: str, sandbox: UUID, ghost_ids: list[str], before_release: Callable[[], None]
) -> list[ReviewOutcome]:
    """Approve every ghost from its own connection and thread, all started together."""
    results: dict[str, ReviewOutcome] = {}
    errors: list[BaseException] = []
    start = threading.Barrier(len(ghost_ids) + 1)

    def client(ghost_id: str) -> None:
        try:
            with psycopg.connect(db_url) as c:
                start.wait(WAIT)
                results[ghost_id] = approve_ghost(
                    c, sandbox, ghost_id, transaction_id=uuid4(), actor_id=f"client-{ghost_id}"
                )
        except BaseException as exc:  # surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=client, args=(g,)) for g in ghost_ids]
    for t in threads:
        t.start()
    start.wait(WAIT)
    before_release()
    for t in threads:
        t.join(WAIT)
    assert not errors, errors
    return [results[g] for g in ghost_ids]


def _check(conn: psycopg.Connection, outcomes: list[ReviewOutcome], sandbox: UUID) -> None:
    by_result = sorted((o.http_status, o.result) for o in outcomes)
    assert by_result == [(200, "applied"), (409, "lost_to_competing")]
    winner = next(o for o in outcomes if o.ok)
    loser = next(o for o in outcomes if not o.ok)
    assert (winner.decision_id, winner.version) == ("D-004", 4)
    conn.commit()
    assert conn.execute(
        "SELECT current_version FROM decisions WHERE sandbox_id = %s AND decision_id = 'D-004'",
        (sandbox,),
    ).fetchone() == (4,)
    assert conn.execute(
        "SELECT count(*) FROM decision_versions WHERE sandbox_id = %s AND decision_id = 'D-004'",
        (sandbox,),
    ).fetchone() == (4,)
    statuses = dict(
        conn.execute(
            "SELECT ghost_id, status::text FROM ghosts WHERE sandbox_id = %s", (sandbox,)
        ).fetchall()
    )
    assert statuses == {winner.ghost_id: "approved", loser.ghost_id: "lost_to_competing"}


@pytest.mark.parametrize("hold_decision", [False, True], ids=["free_race", "both_reach_the_bump"])
def test_s04_simultaneous_approvals(
    conn: psycopg.Connection, db_url: str, hold_decision: bool
) -> None:
    p = propose_competing(conn)
    before = event_counter(conn, p.sandbox_id)

    holder = psycopg.connect(db_url)
    try:
        if hold_decision:
            # Hold D-004 so both approvals lock their own ghost and then queue on the decision
            # row: the case where the winner cannot lock the loser's ghost (SKIP LOCKED) and the
            # loser must find out from its failed version check.
            holder.execute(
                "SELECT 1 FROM decisions WHERE sandbox_id = %s AND decision_id = 'D-004'"
                " FOR UPDATE",
                (p.sandbox_id,),
            )

        def release() -> None:
            if not hold_decision:
                return
            deadline = time.monotonic() + WAIT
            while True:
                holder.execute("SELECT pg_stat_clear_snapshot()")  # stats are cached per txn
                row = holder.execute(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                    " AND wait_event_type = 'Lock' AND query LIKE 'UPDATE decisions%%'"
                ).fetchone()
                if row and row[0] == 2:
                    break
                assert time.monotonic() < deadline, "the approvals never reached the bump"
                time.sleep(0.02)
            holder.rollback()

        outcomes = _approve_both(db_url, p.sandbox_id, [p.ghost_a, p.ghost_b], release)
    finally:
        holder.close()

    _check(conn, outcomes, p.sandbox_id)
    loser = next(o for o in outcomes if not o.ok)
    new = events_after(conn, p.sandbox_id, before)
    assert [(e["type"], e["payload"].get("ghost_id")) for e in new] == [
        ("decision.revised", next(o for o in outcomes if o.ok).ghost_id),
        ("ghost.rejected", loser.ghost_id),
    ]
    assert new[1]["payload"]["reason"] == "lost_to_competing"
