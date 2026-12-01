"""Read-only ``/v1/live/*`` routes for the unlisted ``/live`` page (ACCEPTANCE Script B).

``GET /live/graph``, ``/live/decisions/{id}`` and ``/live/events`` show the one owner sandbox Slack
feeds, without a visitor session: never a visitor's sandbox, never a new session, never budget.
Real Postgres and Redis; Hindsight is the in-memory fake.
"""

import json
import os
import queue
import socket
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2
import psycopg
import pytest
import redis
import uvicorn
from config_values import CONTRACT, ENV
from drift.contract_tools import ContractClient, event_errors

from dv_api import outbox, reset_live
from dv_api.config import load_config
from dv_api.db.migrate import migrate
from dv_api.main import app
from dv_api.memory import BankConfig, InMemoryMemoryLayer
from dv_api.seed import load_moment, load_seed

REPO = Path(__file__).resolve().parents[1]
SEED = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
V1 = "/delphisvision/api/v1"
WAIT = 5.0


@pytest.fixture
def r() -> Iterator[redis.Redis]:
    url = os.environ.get("REDIS_URL")
    if not url:
        pytest.skip("REDIS_URL not set; run `make test` for Redis tests")
    client = redis.Redis.from_url(url)
    yield client
    client.close()


@pytest.fixture
def db(db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[psycopg.Connection]:
    monkeypatch.setenv("DATABASE_URL", db_url)
    with psycopg.connect(db_url, autocommit=True) as c:
        migrate(c)
        load_seed(c, SEED, now=load_moment({"SEED_CLOCK": "2026-12-02"}))
        yield c


@pytest.fixture
def memory() -> InMemoryMemoryLayer:
    memory = InMemoryMemoryLayer()
    memory.create_bank("dv-seed", BankConfig())
    return memory


@pytest.fixture
def owner(db: psycopg.Connection, r: redis.Redis, memory: InMemoryMemoryLayer) -> uuid.UUID:
    """The owner sandbox, built the way Script B step 1 builds it (``make reset-live``)."""
    result = reset_live.reset_live(db, r, memory, load_config(CONTRACT, ENV))
    return result.sandbox_id


@pytest.fixture
def client(
    db: psycopg.Connection, config_env: None, memory: InMemoryMemoryLayer
) -> Iterator[ContractClient]:
    with ContractClient(app, base_url="https://app.test") as c:
        app.state.memory = memory
        yield c


def _count(db: psycopg.Connection, table: str) -> int:
    return int(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0])  # type: ignore[index]


def _visitor(client: ContractClient, db: psycopg.Connection) -> uuid.UUID:
    """A visitor sandbox behind the client's cookie, with D-004 moved to a visitor-only v4."""
    assert client.post(f"{V1}/session").status_code == 200
    session_id = uuid.UUID(client.cookies["dv_session"])
    row = db.execute("SELECT sandbox_id FROM sessions WHERE session_id = %s", (session_id,))
    sandbox_id: uuid.UUID = row.fetchone()[0]  # type: ignore[index]
    with db.transaction():
        db.execute(
            "INSERT INTO decision_versions (sandbox_id, decision_id, version, kind, text)"
            " VALUES (%s, 'D-004', 4, 'revised', 'Visitor-only version.')",
            (sandbox_id,),
        )
        db.execute(
            "UPDATE decisions SET current_version = 4"
            " WHERE sandbox_id = %s AND decision_id = 'D-004'",
            (sandbox_id,),
        )
    return sandbox_id


def _d004(snapshot: dict[str, Any]) -> dict[str, Any]:
    return next(d for d in snapshot["decisions"] if d["decision_id"] == "D-004")


# ---------------------------------------------------------------- graph and decision detail


@pytest.mark.parametrize("path", ["/live/graph", "/live/decisions/D-004"])
def test_live_reads_are_404_until_the_owner_sandbox_is_ready(
    client: ContractClient, db: psycopg.Connection, path: str
) -> None:
    response = client.get(f"{V1}{path}")
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"
    assert _count(db, "sessions") == 0


def test_live_reads_are_404_while_reset_live_holds_the_sandbox(
    client: ContractClient, db: psycopg.Connection, owner: uuid.UUID
) -> None:
    db.execute("UPDATE sandboxes SET state = 'provisioning' WHERE sandbox_id = %s", (owner,))
    assert client.get(f"{V1}/live/graph").status_code == 404


def test_live_graph_shows_the_seed_after_reset_live_without_a_session(
    client: ContractClient, db: psycopg.Connection, owner: uuid.UUID
) -> None:
    """Script B step 1: the graph at /live matches the seed."""
    response = client.get(f"{V1}/live/graph")
    assert response.status_code == 200
    assert "set-cookie" not in response.headers
    snapshot = response.json()
    assert len(snapshot["decisions"]) == len(SEED["decisions"])
    assert _d004(snapshot)["current_version"] == 3
    assert snapshot["ghosts"] == []
    # Read-only: no session, no spend.
    assert _count(db, "sessions") == 0
    assert _count(db, "usage_ledger") == 0


def test_live_reads_never_show_a_visitor_sandbox(
    client: ContractClient, db: psycopg.Connection, owner: uuid.UUID
) -> None:
    visitor = _visitor(client, db)
    assert visitor != owner
    # The visitor's own read sees its v4; the same cookie on /live still sees the owner sandbox.
    assert _d004(client.get(f"{V1}/graph").json())["current_version"] == 4
    assert _d004(client.get(f"{V1}/live/graph").json())["current_version"] == 3
    detail = client.get(f"{V1}/live/decisions/D-004").json()
    assert [v["version"] for v in detail["versions"]] == [1, 2, 3]


def test_live_graph_follows_the_owner_sandbox(
    client: ContractClient, db: psycopg.Connection, owner: uuid.UUID
) -> None:
    """Script B step 4: after Approve in Slack the owner sandbox has v4, and /live shows it."""
    with db.transaction():
        db.execute(
            "INSERT INTO decision_versions (sandbox_id, decision_id, version, kind, text)"
            " VALUES (%s, 'D-004', 4, 'revised', 'Public launch moves a month.')",
            (owner,),
        )
        db.execute(
            "UPDATE decisions SET current_version = 4"
            " WHERE sandbox_id = %s AND decision_id = 'D-004'",
            (owner,),
        )
    assert _d004(client.get(f"{V1}/live/graph").json())["current_version"] == 4
    detail = client.get(f"{V1}/live/decisions/D-004").json()
    assert detail["decision"]["current_version"] == 4


def test_live_decision_unknown_is_404(client: ContractClient, owner: uuid.UUID) -> None:
    response = client.get(f"{V1}/live/decisions/D-999")
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


def test_there_is_no_live_write_route() -> None:
    paths = app.openapi()["paths"]
    live = {path: set(item) for path, item in paths.items() if "/v1/live/" in path}
    assert set(live) == {
        f"{V1}/live/graph",
        f"{V1}/live/events",
        f"{V1}/live/decisions/{{decision_id}}",
    }
    assert all(methods == {"get"} for methods in live.values()), live


# ---------------------------------------------------------------- event stream


@pytest.fixture
def base_url(
    db: psycopg.Connection, r: redis.Redis, config_env: None, monkeypatch: pytest.MonkeyPatch
) -> Iterator[str]:
    monkeypatch.setenv("SSE_HEARTBEAT_SECONDS", "0.3")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            app, log_level="warning", ws="none", lifespan="on", timeout_graceful_shutdown=1
        )
    )
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + WAIT
    while not server.started:
        assert time.monotonic() < deadline, "uvicorn did not start"
        time.sleep(0.02)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(WAIT)
    sock.close()


def _emit(db: psycopg.Connection, r: redis.Redis, sandbox_id: uuid.UUID) -> int:
    with db.transaction():
        seq = outbox.write_event(
            db,
            sandbox_id,
            "usage.updated",
            transaction_id=uuid.uuid4(),
            origin="system",
            payload={"used": 0.01, "limit": 0.15, "state": "ok"},
        )
    outbox.publish_sandbox(db, r, sandbox_id)
    return seq


def _listen(base_url: str, headers: dict[str, str]) -> "queue.Queue[dict[str, Any]]":
    """Opens /live/events and returns a queue of the event envelopes it receives."""
    events: queue.Queue[dict[str, Any]] = queue.Queue()
    ready = threading.Event()

    def read() -> None:
        with httpx2.Client(base_url=base_url, timeout=httpx2.Timeout(WAIT, read=None)) as c:
            try:
                with c.stream("GET", f"{V1}/live/events", headers=headers) as response:
                    if response.status_code != 200:
                        return
                    ready.set()
                    for line in response.iter_lines():
                        if line.startswith("data: "):
                            events.put(json.loads(line[6:]))
            except httpx2.HTTPError:
                return  # the server shut down at the end of the test

    threading.Thread(target=read, daemon=True).start()
    assert ready.wait(WAIT)
    return events


def test_live_events_are_404_until_the_owner_sandbox_is_ready(base_url: str) -> None:
    with httpx2.Client(base_url=base_url, timeout=WAIT) as c:
        response = c.get(f"{V1}/live/events")
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


def test_live_events_stream_the_owner_sandbox_only(
    base_url: str, db: psycopg.Connection, r: redis.Redis, owner: uuid.UUID
) -> None:
    visitor = uuid.uuid4()
    session = uuid.uuid4()
    with db.transaction():
        db.execute(
            "INSERT INTO sandboxes (sandbox_id, kind, state, bank_id, expires_at)"
            " VALUES (%s, 'visitor', 'ready', %s, now() + interval '1 hour')",
            (visitor, f"test-{visitor}"),
        )
        db.execute(
            "INSERT INTO sessions (session_id, sandbox_id, ip_hash) VALUES (%s, %s, 'test')",
            (session, visitor),
        )
    # Even with a visitor's cookie, /live/events streams the owner sandbox.
    events = _listen(base_url, {"Cookie": f"dv_session={session}"})
    _emit(db, r, visitor)
    seq = _emit(db, r, owner)
    envelope = events.get(timeout=WAIT)
    assert event_errors(envelope) == []
    assert envelope["sandbox_id"] == str(owner)
    assert envelope["version_counter"] == seq
    with pytest.raises(queue.Empty):
        events.get(timeout=0.5)
