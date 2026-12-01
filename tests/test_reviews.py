"""``POST /v1/reviews/{ghost_id}`` (DV-043): idempotency, 404/409/429, publish and retain.

The real app against the real Postgres and Redis (Hindsight is the in-memory fake). Every response
goes through ``ContractClient``, which fails the test when it diverges from openapi.yaml.
"""

import json
import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx2
import psycopg
import pytest
import redis
from drift.contract_tools import ContractClient

from dv_api import ghosts, outbox
from dv_api.db.migrate import migrate
from dv_api.main import app
from dv_api.memory import BankConfig, InMemoryMemoryLayer
from dv_api.sandboxes import copy_seed_rows
from dv_api.seed import SEED_BANK_ID, load_moment, load_seed

REPO = Path(__file__).resolve().parents[1]
SEED = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
V1 = "/delphisvision/api/v1"
REVISE = ghosts.Proposal("revision", "Public launch moved a month later.", 0.8, "D-004")


@pytest.fixture
def db(db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[psycopg.Connection]:
    if not os.environ.get("REDIS_URL"):
        pytest.skip("REDIS_URL not set")
    monkeypatch.setenv("DATABASE_URL", db_url)
    with psycopg.connect(db_url, autocommit=True) as c:
        migrate(c)
        load_seed(c, SEED, now=load_moment({"SEED_CLOCK": "2026-12-02"}))
        yield c


@pytest.fixture
def retained() -> list[tuple[uuid.UUID, str, int]]:
    return []


@pytest.fixture
def synced() -> list[str]:
    return []


@pytest.fixture
def client(
    db: psycopg.Connection,
    config_env: None,
    retained: list[tuple[uuid.UUID, str, int]],
    synced: list[str],
) -> Iterator[ContractClient]:
    memory = InMemoryMemoryLayer()
    memory.create_bank("dv-seed", BankConfig())
    with ContractClient(app, base_url="https://app.test") as c:
        app.state.memory = memory
        app.state.enqueue_retain = lambda *args: retained.append(args)
        app.state.enqueue_prompt_sync = synced.append
        yield c


@pytest.fixture
def r() -> Iterator[redis.Redis]:
    client = redis.Redis.from_url(os.environ["REDIS_URL"])
    yield client
    client.close()


def _visitor(client: ContractClient, db: psycopg.Connection) -> uuid.UUID:
    """Start a session in ``client``; returns its sandbox."""
    assert client.post(f"{V1}/session").status_code == 200
    session_id = uuid.UUID(client.cookies["dv_session"])
    row = db.execute("SELECT sandbox_id FROM sessions WHERE session_id = %s", (session_id,))
    return row.fetchone()[0]  # type: ignore[index]


def _ghost(db: psycopg.Connection, sandbox: uuid.UUID, proposal: ghosts.Proposal = REVISE) -> str:
    with db.transaction():
        message = db.execute(
            "INSERT INTO messages (sandbox_id, source, author_id, text, origin, transaction_id)"
            " VALUES (%s, 'sim', 'visitor', 'push the launch a month', 'external', %s)"
            " RETURNING message_id",
            (sandbox, uuid.uuid4()),
        ).fetchone()
        assert message is not None
        ghost = ghosts.create_ghost(
            db, sandbox, message[0], proposal, ttl_seconds=600, transaction_id=uuid.uuid4()
        )
    assert ghost is not None
    return ghost


def _review(
    client: ContractClient, ghost: str, txn: uuid.UUID | None = None, action: str = "approve"
) -> httpx2.Response:
    body = {"action": action, "transaction_id": str(txn or uuid.uuid4()), "origin": "external"}
    return client.post(f"{V1}/reviews/{ghost}", json=body)


def test_double_submit_returns_the_first_result(
    client: ContractClient,
    db: psycopg.Connection,
    r: redis.Redis,
    retained: list[tuple[uuid.UUID, str, int]],
) -> None:
    sandbox = _visitor(client, db)
    ghost = _ghost(db, sandbox)
    txn = uuid.uuid4()

    first = _review(client, ghost, txn)
    second = _review(client, ghost, txn)

    assert first.status_code == second.status_code == 200
    assert (
        first.json()
        == second.json()
        == {
            "ghost_id": ghost,
            "result": "applied",
            "decision_id": "D-004",
            "version": 4,
        }
    )
    assert db.execute(
        "SELECT count(*) FROM decision_versions WHERE sandbox_id = %s AND decision_id = 'D-004'",
        (sandbox,),
    ).fetchone() == (4,)
    assert db.execute("SELECT count(*) FROM review_actions").fetchone() == (1,)
    # Retained once, after commit; the events are on the visitor's stream already.
    assert retained == [(sandbox, "D-004", 4)]
    entries = [json.loads(f[b"data"]) for _, f in r.xrange(outbox.stream_key(sandbox))]
    revised = [e for e in entries if e["type"] == "decision.revised"]
    assert len(revised) == 1 and revised[0]["caused_by_visitor"] is True
    assert revised[0]["transaction_id"] == str(txn)

    # A fresh click on the resolved ghost is a 409, and repeating that click repeats the 409.
    again = uuid.uuid4()
    late = _review(client, ghost, again)
    assert (late.status_code, late.json()["result"]) == (409, "conflict")
    assert _review(client, ghost, again).json() == late.json()
    r.delete(outbox.stream_key(sandbox))


def test_competing_loser_answers_409_lost_to_competing(
    client: ContractClient, db: psycopg.Connection
) -> None:
    sandbox = _visitor(client, db)
    a, b = _ghost(db, sandbox), _ghost(db, sandbox)
    assert _review(client, a).status_code == 200
    response = _review(client, b)
    assert response.status_code == 409
    assert response.json() == {
        "ghost_id": b,
        "result": "lost_to_competing",
        "decision_id": None,
        "version": None,
    }


def test_unknown_ghost_or_session_is_404(client: ContractClient, db: psycopg.Connection) -> None:
    assert _review(client, "gh_nosuchghost1").status_code == 404  # no session yet
    _visitor(client, db)
    assert _review(client, "gh_nosuchghost1").json()["code"] == "not_found"
    # A ghost of another visitor's sandbox is unknown here.
    other_sandbox = uuid.uuid4()
    db.execute(
        "INSERT INTO sandboxes (sandbox_id, kind, state, bank_id, expires_at)"
        " VALUES (%s, 'visitor', 'ready', %s, now() + interval '1 hour')",
        (other_sandbox, f"test-{other_sandbox}"),
    )
    copy_seed_rows(db, SEED_BANK_ID, other_sandbox, 10)
    theirs = _ghost(db, other_sandbox)
    assert _review(client, theirs).status_code == 404
    assert db.execute(
        "SELECT status::text FROM ghosts WHERE ghost_id = %s", (theirs,)
    ).fetchone() == ("pending",)


def test_review_rate_limit_is_429_with_retry_after(
    client: ContractClient, db: psycopg.Connection
) -> None:
    _visitor(client, db)
    limit = app.state.config.rate_limits.review_actions_per_session_per_minute
    statuses = [_review(client, "gh_nosuchghost1").status_code for _ in range(limit)]
    assert statuses == [404] * limit
    refused = _review(client, "gh_nosuchghost1")
    assert refused.status_code == 429
    assert refused.json()["code"] == "rate_limited"
    assert int(refused.headers["Retry-After"]) >= 1


def test_review_pushes_the_sandbox_expiry_out(
    client: ContractClient, db: psycopg.Connection
) -> None:
    sandbox = _visitor(client, db)
    ghost = _ghost(db, sandbox)
    db.execute(
        "UPDATE sandboxes SET expires_at = now() + interval '5 seconds' WHERE sandbox_id = %s",
        (sandbox,),
    )
    assert _review(client, ghost).status_code == 200
    left = db.execute(
        "SELECT expires_at - now() FROM sandboxes WHERE sandbox_id = %s", (sandbox,)
    ).fetchone()
    assert left is not None
    assert left[0].total_seconds() > app.state.config.sandbox.idle_ttl_seconds - 60


def test_reject_then_double_submit(
    client: ContractClient, db: psycopg.Connection, synced: list[str]
) -> None:
    sandbox = _visitor(client, db)
    a, b = _ghost(db, sandbox), _ghost(db, sandbox)
    txn = uuid.uuid4()
    first = _review(client, a, txn, "reject")
    assert (first.status_code, first.json()["result"]) == (200, "rejected")
    assert _review(client, a, txn, "reject").json() == first.json()
    assert db.execute("SELECT status::text FROM ghosts WHERE ghost_id = %s", (a,)).fetchone() == (
        "rejected",
    )
    # The rejected ghost cannot be approved any more; the survivor still can.
    assert _review(client, a).status_code == 409
    assert _review(client, b).json()["result"] == "applied"
    assert synced == [a, b]  # one Slack prompt sync per ghost that left pending
