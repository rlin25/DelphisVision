"""S14 Sandbox isolation (seed/golden-cases.json ``scenario_cases``). Implemented by DV-041.

Steps:
    1. Visitor A approves a revision
    2. Visitor B loads /graph and listens to /events

Expect:
    - Visitor B sees no change and receives no event

Runs the real app in uvicorn on a loopback socket (the ``base_url`` and ``listen`` fixtures of
``tests/test_events_sse.py``) with two visitor sandboxes copied from the seed, as ``POST /session``
provisions them. Visitor A's events go through the outbox to A's Redis stream, and A's listener
is the control: it does receive them.
"""

import uuid

import httpx2
import psycopg
import redis
from test_events_sse import (  # noqa: F401  (pytest fixtures)
    EVENTS_PATH,
    Listen,
    base_url,
    db,
    listen,
    r,
)

from dv_api import ghosts, outbox
from dv_api.review import approve_ghost
from dv_api.sandboxes import copy_seed_rows
from dv_api.seed import SEED_BANK_ID, load_seed
from scenarios.review_tools import SEED, SEED_MOMENT

GRAPH_PATH = EVENTS_PATH.removesuffix("/events") + "/graph"


def _visitor(conn: psycopg.Connection, streams: redis.Redis) -> tuple[uuid.UUID, uuid.UUID]:
    """A ready visitor sandbox copied from the seed, with a session: (sandbox_id, session_id)."""
    sbx, session = uuid.uuid4(), uuid.uuid4()
    conn.execute(
        "INSERT INTO sandboxes (sandbox_id, kind, state, bank_id, expires_at)"
        " VALUES (%s, 'visitor', 'ready', %s, now() + interval '1 hour')",
        (sbx, f"test-{sbx}"),
    )
    copy_seed_rows(conn, SEED_BANK_ID, sbx, 10)
    conn.execute(
        "INSERT INTO sessions (session_id, sandbox_id, ip_hash) VALUES (%s, %s, 'test')",
        (session, sbx),
    )
    streams.delete(outbox.stream_key(sbx))
    return sbx, session


def _graph(url: str, session: uuid.UUID) -> dict[str, object]:
    response = httpx2.get(f"{url}{GRAPH_PATH}", cookies={"dv_session": str(session)})
    assert response.status_code == 200
    return response.json()


def test_s14_sandbox_isolation(
    db: str,  # noqa: F811
    r: redis.Redis,  # noqa: F811
    base_url: str,  # noqa: F811
    listen: Listen,  # noqa: F811
) -> None:
    with psycopg.connect(db, autocommit=True) as conn:
        load_seed(conn, SEED, now=SEED_MOMENT)
        sbx_a, session_a = _visitor(conn, r)
        sbx_b, session_b = _visitor(conn, r)

        graph_b = _graph(base_url, session_b)
        listener_a = listen(session_a)
        listener_b = listen(session_b)

        # Visitor A's revision ghost on D-004, then A approves it.
        message = conn.execute(
            "INSERT INTO messages (sandbox_id, source, author_id, text, origin, transaction_id)"
            " VALUES (%s, 'sim', 'visitor', 'push the launch a month', 'external', %s)"
            " RETURNING message_id",
            (sbx_a, uuid.uuid4()),
        ).fetchone()
        assert message is not None
        with conn.transaction():
            ghost = ghosts.create_ghost(
                conn,
                sbx_a,
                message[0],
                ghosts.Proposal("revision", "Launch moved a month.", 0.8, "D-004"),
                ttl_seconds=600,
                transaction_id=uuid.uuid4(),
            )
        assert ghost is not None
        outbox.publish_sandbox(conn, r, sbx_a)
        outcome = approve_ghost(
            conn, sbx_a, ghost, transaction_id=uuid.uuid4(), actor_id="visitor", redis_client=r
        )
        assert (outcome.result, outcome.decision_id, outcome.version) == ("applied", "D-004", 4)

        # A sees its own approval live...
        _, proposed = listener_a.next_event()
        _, revised = listener_a.next_event()
        assert (proposed["type"], revised["type"]) == ("ghost.proposed", "decision.revised")
        assert revised["sandbox_id"] == str(sbx_a) and revised["caused_by_visitor"] is True

        # ...B receives no event and its graph is unchanged.
        listener_b.assert_quiet(1.0)
        assert _graph(base_url, session_b) == graph_b
        d004 = [v for v in graph_b["versions"] if v["decision_id"] == "D-004"]  # type: ignore[index, union-attr]
        assert [v["version"] for v in d004] == [1, 2, 3]
        assert conn.execute(
            "SELECT count(*) FROM event_log WHERE sandbox_id = %s", (sbx_b,)
        ).fetchone() == (0,)
        assert r.xlen(outbox.stream_key(sbx_b)) == 0

        # A's ghost is not reachable from B's sandbox either.
        assert conn.execute(
            "SELECT count(*) FROM ghosts WHERE sandbox_id = %s", (sbx_b,)
        ).fetchone() == (0,)
