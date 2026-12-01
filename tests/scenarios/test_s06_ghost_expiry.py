"""S06 Ghost expiry (seed/golden-cases.json ``scenario_cases``). Implemented by DV-042.

Steps:
    1. Create a ghost
    2. Advance the clock past ghost_ttl_seconds and run the sweep
    3. Try to approve it

Expect:
    - ghost.expired with reason expired_never_reviewed
    - Graph unchanged
    - Approve returns 409

Step 3 goes through :func:`dv_api.ghost_lifecycle.claim_review`, the idempotency and ghost checks
that every approve runs first (ghost-state-machine.md section 3 steps 1 and 2).
"""

import json
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import psycopg
from config_values import CONTRACT, ENV
from drift.contract_tools import event_errors

from dv_api import ghosts
from dv_api.config import load_config
from dv_api.db.migrate import migrate
from dv_api.ghost_lifecycle import ReviewOutcome, claim_review, expire_ghosts
from dv_api.graph import graph_snapshot
from dv_api.outbox import _envelope
from dv_api.seed import load_moment, load_seed

REPO = Path(__file__).resolve().parents[2]
SEED = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
TTL = load_config(CONTRACT, ENV).review.ghost_ttl_seconds


def test_s06_ghost_expiry(conn: psycopg.Connection) -> None:
    migrate(conn)
    sandbox = load_seed(conn, SEED, now=load_moment({"SEED_CLOCK": "2026-12-02"})).sandbox_id
    conn.commit()

    # 1. a revision ghost on D-004
    msg = conn.execute(
        "INSERT INTO messages (sandbox_id, source, author_id, text, origin, transaction_id)"
        " VALUES (%s, 'sim', 'visitor', 'Launch moves to March.', 'external', %s)"
        " RETURNING message_id",
        (sandbox, uuid4()),
    ).fetchone()
    assert msg is not None
    proposal = ghosts.Proposal(
        "revision", "Launch moves to March.", 0.9, target_decision_id="D-004"
    )
    ghost_id = ghosts.create_ghost(
        conn, sandbox, msg[0], proposal, ttl_seconds=TTL, transaction_id=uuid4()
    )
    assert ghost_id is not None
    conn.commit()
    graph_before = graph_snapshot(conn, sandbox)
    assert [g.ghost_id for g in graph_before.ghosts] == [ghost_id]
    seq_before = graph_before.last_event_id

    # 2. advance the clock past the TTL and run the sweep
    row = conn.execute(
        "SELECT expires_at - created_at, expires_at FROM ghosts WHERE ghost_id = %s", (ghost_id,)
    ).fetchone()
    assert row is not None and row[0] == timedelta(seconds=TTL)
    assert expire_ghosts(conn, row[1] - timedelta(seconds=1)) == 0  # not yet
    assert expire_ghosts(conn, row[1] + timedelta(seconds=1)) == 1

    events = conn.execute(
        "SELECT seq, type, transaction_id, origin::text, caused_by_visitor, payload, ts"
        " FROM event_log WHERE sandbox_id = %s AND type = 'ghost.expired'",
        (sandbox,),
    ).fetchall()
    assert len(events) == 1
    envelope = _envelope(sandbox, events[0])
    assert event_errors(envelope) == []
    assert envelope["payload"] == {"ghost_id": ghost_id, "reason": "expired_never_reviewed"}
    assert envelope["origin"] == "system"
    status = conn.execute(
        "SELECT status::text, resolved_by, resolved_at IS NOT NULL FROM ghosts WHERE ghost_id = %s",
        (ghost_id,),
    ).fetchone()
    assert status == ("expired", "system", True)

    # graph unchanged: same decisions, versions and edges; the ghost is gone
    graph_after = graph_snapshot(conn, sandbox)
    assert graph_after.decisions == graph_before.decisions
    assert graph_after.versions == graph_before.versions
    assert graph_after.edges == graph_before.edges
    assert graph_after.ghosts == []
    assert graph_after.last_event_id != seq_before

    # 3. approve it: 409, and nothing changes
    outcome = claim_review(
        conn,
        sandbox,
        ghost_id,
        action="approve",
        transaction_id=uuid4(),
        origin="external",
        actor_id="visitor",
    )
    conn.commit()
    assert isinstance(outcome, ReviewOutcome)
    assert (outcome.result, outcome.http_status, outcome.ghost_status) == (
        "conflict",
        409,
        "expired",
    )
    assert conn.execute(
        "SELECT action, result FROM review_actions WHERE ghost_id = %s", (ghost_id,)
    ).fetchall() == [("approve", "conflict")]
    final = graph_snapshot(conn, sandbox)
    assert final.decisions == graph_before.decisions and final.versions == graph_before.versions
    assert final.last_event_id == graph_after.last_event_id
