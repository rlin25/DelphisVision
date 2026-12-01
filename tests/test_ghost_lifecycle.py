"""``dv_api.ghost_lifecycle`` (DV-042): reject, the review preamble, the expiry sweep and its
Celery beat task. The end-to-end expiry path is scenario S06."""

import json
import os
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
from config_values import CONTRACT, ENV
from drift.contract_tools import event_errors

from dv_api import ghosts
from dv_api.config import load_config
from dv_api.db.migrate import migrate
from dv_api.ghost_lifecycle import (
    ClaimedReview,
    GhostNotFound,
    ReviewOutcome,
    claim_review,
    expire_ghosts,
    reject_ghost,
)
from dv_api.outbox import _envelope, redis_client, stream_key
from dv_api.seed import load_moment, load_seed
from dv_api.worker import app as worker_app
from dv_api.worker import tasks

REPO = Path(__file__).resolve().parent.parent
SEED = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
REVISE = ghosts.Proposal("revision", "Launch moved.", 0.8, target_decision_id="D-004")
NEW = ghosts.Proposal("new_decision", "Ship it.", 0.9, proposed_title="Ship")


@pytest.fixture
def sandbox(conn: psycopg.Connection) -> UUID:
    migrate(conn)
    sandbox_id = load_seed(conn, SEED, now=load_moment({"SEED_CLOCK": "2026-12-02"})).sandbox_id
    conn.commit()
    return sandbox_id


def _ghost(conn: psycopg.Connection, sandbox: UUID, proposal: ghosts.Proposal) -> str:
    msg = conn.execute(
        "INSERT INTO messages (sandbox_id, source, author_id, text, origin, transaction_id)"
        " VALUES (%s, 'sim', 'visitor', 'x', 'external', %s) RETURNING message_id",
        (sandbox, uuid4()),
    ).fetchone()
    assert msg is not None
    ghost_id = ghosts.create_ghost(
        conn, sandbox, msg[0], proposal, ttl_seconds=600, transaction_id=uuid4()
    )
    assert ghost_id is not None
    conn.commit()  # one transaction per ghost, as in the worker: created_at orders the group
    return ghost_id


def _events(conn: psycopg.Connection, sandbox: UUID, after: int = 0) -> list[tuple[str, ...]]:
    """(type, ghost_id, reason or competing_with, origin) for each ghost event after ``after``."""
    rows = conn.execute(
        "SELECT seq, type, transaction_id, origin::text, caused_by_visitor, payload, ts"
        " FROM event_log WHERE sandbox_id = %s AND seq > %s ORDER BY seq",
        (sandbox, after),
    ).fetchall()
    out = []
    for row in rows:
        envelope = _envelope(sandbox, row)
        assert event_errors(envelope) == []
        p = envelope["payload"]
        detail = p["reason"] if "reason" in p else tuple(p["competing_with"])
        out.append((envelope["type"], p["ghost_id"], detail, envelope["origin"]))
    return out


def _seq(conn: psycopg.Connection, sandbox: UUID) -> int:
    row = conn.execute(
        "SELECT event_counter FROM sandboxes WHERE sandbox_id = %s", (sandbox,)
    ).fetchone()
    assert row is not None
    return int(row[0])


def _status(conn: psycopg.Connection, ghost_id: str) -> tuple[str, str | None]:
    row = conn.execute(
        "SELECT status::text, resolved_by FROM ghosts WHERE ghost_id = %s", (ghost_id,)
    ).fetchone()
    assert row is not None
    return row[0], row[1]


def _reject(conn: psycopg.Connection, sandbox: UUID, ghost_id: str, txn: UUID) -> ReviewOutcome:
    return reject_ghost(
        conn, sandbox, ghost_id, transaction_id=txn, origin="external", actor_id="visitor"
    )


def test_reject_resolves_and_shrinks_the_group(conn: psycopg.Connection, sandbox: UUID) -> None:
    a = _ghost(conn, sandbox, REVISE)
    b = _ghost(conn, sandbox, REVISE)
    before = _seq(conn, sandbox)
    conn.commit()
    out = _reject(conn, sandbox, a, uuid4())
    # an idle connection gets a transaction of its own, committed on return
    assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
    assert (out.result, out.ghost_status, out.http_status, out.duplicate) == (
        "applied",
        "rejected",
        200,
        False,
    )
    assert _status(conn, a) == ("rejected", "visitor")
    assert _events(conn, sandbox, before) == [
        ("ghost.rejected", a, "rejected", "external"),
        ("ghost.competing", b, (), "external"),
    ]
    assert out.seqs == [before + 1, before + 2]


def test_reject_is_idempotent_and_conflicts(conn: psycopg.Connection, sandbox: UUID) -> None:
    a = _ghost(conn, sandbox, NEW)
    txn = uuid4()
    first = _reject(conn, sandbox, a, txn)
    before = _seq(conn, sandbox)
    again = _reject(conn, sandbox, a, txn)
    assert (again.result, again.duplicate, again.seqs, again.http_status) == (
        "applied",
        True,
        [],
        200,
    )
    assert first.result == "applied" and _seq(conn, sandbox) == before
    other = _reject(conn, sandbox, a, uuid4())  # a second, different click
    assert (other.result, other.ghost_status, other.http_status) == ("conflict", "rejected", 409)
    assert _seq(conn, sandbox) == before
    results = conn.execute("SELECT result FROM review_actions ORDER BY id").fetchall()
    assert results == [("applied",), ("conflict",)]
    with pytest.raises(GhostNotFound):
        _reject(conn, sandbox, "gh_missing0000", uuid4())


def test_reject_of_an_overdue_ghost_expires_it(conn: psycopg.Connection, sandbox: UUID) -> None:
    a = _ghost(conn, sandbox, REVISE)
    b = _ghost(conn, sandbox, REVISE)
    conn.execute(
        "UPDATE ghosts SET expires_at = now() - interval '1 second' WHERE ghost_id = %s", (a,)
    )
    conn.commit()
    before = _seq(conn, sandbox)
    out = _reject(conn, sandbox, a, uuid4())
    assert (out.result, out.ghost_status, out.http_status) == ("expired", "expired", 409)
    assert _status(conn, a) == ("expired", "system")
    assert _events(conn, sandbox, before) == [
        ("ghost.expired", a, "expired_never_reviewed", "external"),
        ("ghost.competing", b, (), "external"),
    ]


def test_claim_review_leaves_the_ghost_locked_for_approve(
    conn: psycopg.Connection, sandbox: UUID
) -> None:
    a = _ghost(conn, sandbox, REVISE)
    claimed = claim_review(
        conn,
        sandbox,
        a,
        action="approve",
        transaction_id=uuid4(),
        origin="external",
        actor_id="visitor",
    )
    assert isinstance(claimed, ClaimedReview)
    assert claimed.ghost["ghost_id"] == a and claimed.ghost["base_version"] >= 1
    assert claimed.ghost["status"] == "pending"
    conn.rollback()


def test_expiry_sweep(conn: psycopg.Connection, sandbox: UUID) -> None:
    a = _ghost(conn, sandbox, REVISE)
    b = _ghost(conn, sandbox, REVISE)
    c = _ghost(conn, sandbox, REVISE)
    n = _ghost(conn, sandbox, NEW)
    # a and b are overdue, c is not: the group falls back to c alone
    conn.execute(
        "UPDATE ghosts SET expires_at = now() - interval '1 minute' WHERE ghost_id = ANY(%s)",
        ([a, b],),
    )
    conn.commit()
    before = _seq(conn, sandbox)
    assert expire_ghosts(conn) == 2
    assert _status(conn, a) == ("expired", "system") and _status(conn, b) == ("expired", "system")
    assert _status(conn, c) == ("pending", None) and _status(conn, n) == ("pending", None)
    assert _events(conn, sandbox, before) == [
        ("ghost.expired", a, "expired_never_reviewed", "system"),
        ("ghost.expired", b, "expired_never_reviewed", "system"),
        ("ghost.competing", c, (), "system"),
    ]
    assert expire_ghosts(conn) == 0
    # advancing the clock expires the rest; a lone survivor-less group says nothing more
    later = conn.execute("SELECT max(expires_at) FROM ghosts").fetchone()
    assert later is not None
    before = _seq(conn, sandbox)
    assert expire_ghosts(conn, later[0] + timedelta(seconds=1)) == 2
    assert [e[:3] for e in _events(conn, sandbox, before)] == [
        ("ghost.expired", c, "expired_never_reviewed"),
        ("ghost.expired", n, "expired_never_reviewed"),
    ]


def test_beat_schedules_the_expiry_task() -> None:
    config = load_config(CONTRACT, ENV)
    assert worker_app.EXPIRE_INTERVAL_SECONDS == config.review.expire_sweep_seconds
    schedule = worker_app.celery_app.conf.beat_schedule["expire-ghosts"]
    assert schedule == {"task": "dv.expire_ghosts", "schedule": worker_app.EXPIRE_INTERVAL_SECONDS}
    assert tasks.expire_ghosts_task.name in worker_app.celery_app.tasks


def test_expiry_task_publishes(
    conn: psycopg.Connection, sandbox: UUID, db_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not os.environ.get("REDIS_URL"):
        pytest.skip("REDIS_URL not set")
    a = _ghost(conn, sandbox, NEW)
    conn.execute(
        "UPDATE ghosts SET expires_at = now() - interval '1 second' WHERE ghost_id = %s", (a,)
    )
    conn.commit()
    monkeypatch.setenv("DATABASE_URL", db_url)
    r = redis_client()
    r.delete(stream_key(sandbox))
    try:
        assert tasks.expire_ghosts_task.apply().get() == 1
        last = r.xrevrange(stream_key(sandbox), count=1)
        assert json.loads(last[0][1][b"data"])["type"] == "ghost.expired"
        assert conn.execute(
            "SELECT count(*) FROM event_log WHERE sandbox_id = %s AND published_at IS NULL",
            (sandbox,),
        ).fetchone() == (0,)
    finally:
        r.delete(stream_key(sandbox))
