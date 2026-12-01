"""``dv_api.review.approve_ghost`` (DV-041) beyond the scenarios: idempotency, the 409 results,
sandbox scoping and the after-commit steps (publish, ``dv.retain_version``)."""

import os
import threading
from collections.abc import Iterator
from uuid import UUID, uuid4

import psycopg
import pytest
import redis
from scenarios.review_tools import event_counter, events_after, golden_ghost, seeded

from dv_api import outbox
from dv_api.review import GhostNotFound, ReviewOutcome, approve_ghost


@pytest.fixture
def sandbox(conn: psycopg.Connection) -> UUID:
    return seeded(conn)


def _approve(
    conn: psycopg.Connection, sandbox: UUID, ghost: str, txn: UUID | None = None
) -> ReviewOutcome:
    conn.commit()  # approve runs its own transaction
    return approve_ghost(conn, sandbox, ghost, transaction_id=txn or uuid4(), actor_id="visitor")


def test_double_submit_returns_the_first_result(conn: psycopg.Connection, sandbox: UUID) -> None:
    ghost, _ = golden_ghost(conn, sandbox, "G01")
    txn = uuid4()
    first = _approve(conn, sandbox, ghost, txn)
    counter = event_counter(conn, sandbox)
    second = _approve(conn, sandbox, ghost, txn)
    assert not first.duplicate and second.duplicate
    assert (
        second.body()
        == first.body()
        == {
            "ghost_id": ghost,
            "result": "applied",
            "decision_id": "D-004",
            "version": 4,
        }
    )
    assert second.http_status == 200
    assert event_counter(conn, sandbox) == counter  # nothing written the second time
    assert conn.execute("SELECT count(*), min(result) FROM review_actions").fetchone() == (
        1,
        "applied",
    )
    # A new transaction_id on the resolved ghost is a 409 conflict, recorded as such.
    third = _approve(conn, sandbox, ghost)
    assert (third.result, third.http_status, third.duplicate) == ("conflict", 409, False)


def test_expired_ghost_is_resolved_expired(conn: psycopg.Connection, sandbox: UUID) -> None:
    a, _ = golden_ghost(conn, sandbox, "G01")
    b, _ = golden_ghost(conn, sandbox, "G01")
    conn.execute(
        "UPDATE ghosts SET expires_at = now() - interval '1 second' WHERE ghost_id = %s", (a,)
    )
    before = event_counter(conn, sandbox)
    outcome = _approve(conn, sandbox, a)
    assert (outcome.result, outcome.http_status) == ("expired", 409)
    assert conn.execute("SELECT status::text FROM ghosts WHERE ghost_id = %s", (a,)).fetchone() == (
        "expired",
    )
    # ghost.expired, then the group shrinks to b alone
    new = events_after(conn, sandbox, before)
    assert [(e["type"], e["payload"]["ghost_id"]) for e in new] == [
        ("ghost.expired", a),
        ("ghost.competing", b),
    ]
    assert new[0]["payload"]["reason"] == "expired_never_reviewed"
    assert new[1]["payload"]["competing_with"] == []


def test_ghost_of_another_sandbox_is_not_found(conn: psycopg.Connection, sandbox: UUID) -> None:
    ghost, _ = golden_ghost(conn, sandbox, "G01")
    with pytest.raises(GhostNotFound):
        approve_ghost(conn, uuid4(), ghost, transaction_id=uuid4(), actor_id="visitor")
    with pytest.raises(GhostNotFound):
        _approve(conn, sandbox, "gh_doesnotexist")
    assert conn.execute("SELECT count(*) FROM review_actions").fetchone() == (0,)


def test_refuses_to_run_inside_an_open_transaction(conn: psycopg.Connection, sandbox: UUID) -> None:
    ghost, _ = golden_ghost(conn, sandbox, "G01")
    conn.execute("SELECT 1")
    with pytest.raises(RuntimeError, match="commit first"):
        approve_ghost(conn, sandbox, ghost, transaction_id=uuid4(), actor_id="visitor")


@pytest.fixture
def r() -> Iterator[redis.Redis]:
    url = os.environ.get("REDIS_URL")
    if not url:
        pytest.skip("REDIS_URL not set")
    client = redis.Redis.from_url(url)
    yield client
    client.close()


def test_after_commit_publishes_and_enqueues_the_retain(
    conn: psycopg.Connection, sandbox: UUID, r: redis.Redis
) -> None:
    r.delete(outbox.stream_key(sandbox))
    ghost, _ = golden_ghost(conn, sandbox, "G17")
    retained: list[tuple[UUID, str, int]] = []
    txn = uuid4()

    def approve() -> None:
        approve_ghost(
            conn,
            sandbox,
            ghost,
            transaction_id=txn,
            actor_id="visitor",
            redis_client=r,
            enqueue_retain=lambda *args: retained.append(args),
        )

    approve()
    assert retained == [(sandbox, "D-026", 1)]
    assert conn.execute(
        "SELECT count(*) FROM event_log WHERE sandbox_id = %s AND published_at IS NULL", (sandbox,)
    ).fetchone() == (0,)
    conn.commit()
    approve()  # duplicate: no second retain
    assert retained == [(sandbox, "D-026", 1)]
    r.delete(outbox.stream_key(sandbox))


def test_two_simultaneous_approvals_of_one_ghost_do_not_deadlock(
    conn: psycopg.Connection, sandbox: UUID, db_url: str
) -> None:
    """Both review_actions inserts hold KEY SHARE on the ghost; the ghost lock must not conflict
    with it (FOR NO KEY UPDATE), or the two would deadlock."""
    ghost, _ = golden_ghost(conn, sandbox, "G01")
    results: list[ReviewOutcome] = []
    errors: list[BaseException] = []
    start = threading.Barrier(2)

    def client() -> None:
        try:
            with psycopg.connect(db_url) as c:
                start.wait(10)
                results.append(
                    approve_ghost(c, sandbox, ghost, transaction_id=uuid4(), actor_id="v")
                )
        except BaseException as exc:
            errors.append(exc)

    for _ in range(5):  # repeat: the interleaving varies
        threads = [threading.Thread(target=client) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        assert not errors, errors
        assert all(r.result in ("applied", "conflict") for r in results)
    assert sorted(r.result for r in results).count("applied") == 1


def test_prompt_sync_is_queued_for_every_ghost_that_left_pending(
    conn: psycopg.Connection, sandbox: UUID
) -> None:
    a, _ = golden_ghost(conn, sandbox, "G01")
    b, _ = golden_ghost(conn, sandbox, "G01")
    synced: list[str] = []
    txn = uuid4()
    for _ in range(2):  # the repeat queues nothing
        outcome = approve_ghost(
            conn,
            sandbox,
            a,
            transaction_id=txn,
            actor_id="U1",
            source="slack",
            enqueue_prompt_sync=synced.append,
        )
    assert outcome.duplicate
    assert synced == [a, b]
