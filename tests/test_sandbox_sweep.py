"""Sandbox idle expiry sweep and bank deletion (DV-073): scenario S15.

Contract: ``contracts/ghost-state-machine.md`` section 8, ``contracts/config.yaml`` ``sandbox``.
The real app against the real Postgres and Redis; Hindsight is the in-memory fake.
"""

import os
import threading
import time
import uuid
from collections.abc import Callable, Iterator

import psycopg
import pytest
import redis
from config_values import CONTRACT, ENV
from drift.contract_tools import ContractClient
from test_sessions import SEED, SESSION, SlowCloneMemory, Visit

from dv_api import outbox, sandbox_sweep
from dv_api.config import Config, load_config
from dv_api.db.migrate import migrate
from dv_api.main import app
from dv_api.memory import BankConfig, InMemoryMemoryLayer, MemoryLayerError
from dv_api.seed import load_moment, load_seed

EVENTS = "/delphisvision/api/v1/events"
# Every table that holds a visitor sandbox's own data.
DATA_TABLES = (
    "people",
    "decisions",
    "decision_versions",
    "decision_people",
    "decision_edges",
    "decision_evidence",
    "messages",
    "ghosts",
    "review_actions",
    "event_log",
)


class FlakyDeleteMemory(SlowCloneMemory):
    """Bank deletion fails while ``delete_fails`` is set; everything else works."""

    delete_fails = False

    def delete_bank(self, bank_id: str) -> None:
        if self.delete_fails:
            raise MemoryLayerError("unreachable", "injected")
        super().delete_bank(bank_id)


@pytest.fixture
def config() -> Config:
    return load_config(CONTRACT, ENV)


@pytest.fixture
def db(db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[psycopg.Connection]:
    monkeypatch.setenv("DATABASE_URL", db_url)
    with psycopg.connect(db_url, autocommit=True) as c:
        migrate(c)
        load_seed(c, SEED, now=load_moment({"SEED_CLOCK": "2026-12-02"}))
        yield c


@pytest.fixture
def r() -> Iterator[redis.Redis]:
    url = os.environ.get("REDIS_URL")
    if not url:
        pytest.skip("REDIS_URL not set; run `make test` for Redis tests")
    client = redis.Redis.from_url(url)
    yield client
    client.close()


@pytest.fixture
def memory() -> FlakyDeleteMemory:
    memory = FlakyDeleteMemory()
    memory.create_bank("dv-seed", BankConfig())
    return memory


@pytest.fixture
def visit(
    db: psycopg.Connection, r: redis.Redis, config_env: None, memory: InMemoryMemoryLayer
) -> Iterator[Visit]:
    with ContractClient(app) as server:
        app.state.memory = memory
        yield Visit(server)


def _one(conn: psycopg.Connection, sql: str, *params: object) -> tuple:
    row = conn.execute(sql, params).fetchone()
    assert row is not None
    return row


def _sandbox_of(db: psycopg.Connection, session: str) -> tuple[uuid.UUID, str, str]:
    return _one(
        db,
        "SELECT b.sandbox_id, b.bank_id, b.state::text"
        " FROM sessions s JOIN sandboxes b USING (sandbox_id) WHERE s.session_id = %s",
        uuid.UUID(session),
    )


def _use(db: psycopg.Connection, r: redis.Redis, sbx: uuid.UUID) -> None:
    """What a visitor leaves behind: a message, a reviewed ghost and a published event."""
    with db.transaction():
        (message,) = _one(
            db,
            "INSERT INTO messages (sandbox_id, source, author_id, text, origin, transaction_id)"
            " VALUES (%s, 'sim', 'visitor', 'push the launch', 'external', %s)"
            " RETURNING message_id",
            sbx,
            uuid.uuid4(),
        )
        ghost = f"gh_{uuid.uuid4().hex[:12]}"
        db.execute(
            "INSERT INTO ghosts (ghost_id, sandbox_id, kind, target_decision_id, base_version,"
            " message_id, proposed_text, confidence, expires_at, status, resolved_at)"
            " VALUES (%s, %s, 'revision', 'D-004', 3, %s, 'Launch moves', 0.9, now(),"
            " 'rejected', now())",
            (ghost, sbx, message),
        )
        db.execute(
            "INSERT INTO review_actions (sandbox_id, ghost_id, transaction_id, action, actor_id,"
            " origin, result) VALUES (%s, %s, %s, 'reject', 'visitor', 'external', 'applied')",
            (sbx, ghost, uuid.uuid4()),
        )
        outbox.write_event(
            db,
            sbx,
            "ghost.rejected",
            transaction_id=uuid.uuid4(),
            origin="external",
            payload={"ghost_id": ghost, "reason": "rejected"},
        )
    outbox.publish_sandbox(db, r, sbx)


def _idle(db: psycopg.Connection, sbx: uuid.UUID, config: Config) -> None:
    """Move the sandbox's last activity back past ``idle_ttl_seconds``."""
    db.execute(
        "UPDATE sandboxes SET last_active_at = now() - %s * interval '1 second',"
        " expires_at = now() - interval '1 second' WHERE sandbox_id = %s",
        (config.sandbox.idle_ttl_seconds + 1, sbx),
    )


def _counts(db: psycopg.Connection, sbx: uuid.UUID) -> dict[str, int]:
    return {
        t: _one(db, f"SELECT count(*) FROM {t} WHERE sandbox_id = %s", sbx)[0] for t in DATA_TABLES
    }


# ---------------------------------------------------------------------------
# S15
# ---------------------------------------------------------------------------


def test_s15_idle_sandbox_is_deleted_and_the_same_cookie_gets_a_fresh_one(
    visit: Visit, db: psycopg.Connection, r: redis.Redis, memory: FlakyDeleteMemory, config: Config
) -> None:
    browser = visit()
    cookie = browser.post(SESSION).cookies["dv_session"]
    sbx, bank, _ = _sandbox_of(db, cookie)
    _use(db, r, sbx)
    assert r.exists(outbox.stream_key(sbx)) and bank in memory.banks
    seed_rows = _counts(db, _one(db, "SELECT sandbox_id FROM sandboxes WHERE kind = 'seed'")[0])

    _idle(db, sbx, config)
    assert sandbox_sweep.sweep(db, memory, r) == sandbox_sweep.SweepResult(1, 1, 0)

    assert _sandbox_of(db, cookie)[2] == "deleted"
    assert bank not in memory.banks
    assert not r.exists(outbox.stream_key(sbx))
    assert set(_counts(db, sbx).values()) == {0}
    seed = _one(db, "SELECT sandbox_id FROM sandboxes WHERE kind = 'seed'")[0]
    assert _counts(db, seed) == seed_rows and "dv-seed" in memory.banks

    # A request on the expired session is told to start over, and starting over works.
    assert browser.get(EVENTS, headers={"Cookie": f"dv_session={cookie}"}).status_code == 404
    response = browser.post(SESSION, headers={"Cookie": f"dv_session={cookie}"})
    assert response.status_code == 200
    fresh, fresh_bank, state = _sandbox_of(db, response.cookies["dv_session"])
    assert fresh != sbx and state == "ready" and fresh_bank in memory.banks
    assert _one(db, "SELECT count(*) FROM decisions WHERE sandbox_id = %s", fresh)[0] > 0


def test_a_sandbox_still_within_its_idle_time_is_left_alone(
    visit: Visit, db: psycopg.Connection, r: redis.Redis, memory: FlakyDeleteMemory
) -> None:
    cookie = visit().post(SESSION).cookies["dv_session"]
    assert sandbox_sweep.sweep(db, memory, r) == sandbox_sweep.SweepResult(0, 0, 0)
    sbx, bank, state = _sandbox_of(db, cookie)
    assert state == "ready" and bank in memory.banks


def test_a_sandbox_past_its_expiry_is_unusable_before_the_sweep_runs(
    visit: Visit, db: psycopg.Connection, config: Config
) -> None:
    browser = visit()
    cookie = browser.post(SESSION).cookies["dv_session"]
    _idle(db, _sandbox_of(db, cookie)[0], config)
    assert browser.get(EVENTS).status_code == 404
    assert browser.post(SESSION).cookies["dv_session"] != cookie


def test_sandboxes_without_an_expiry_are_never_swept(
    db: psycopg.Connection, r: redis.Redis, memory: FlakyDeleteMemory
) -> None:
    db.execute(
        "INSERT INTO sandboxes (kind, state, bank_id) VALUES ('slack', 'ready', 'dv-slack-live')"
    )
    db.execute("UPDATE sandboxes SET last_active_at = now() - interval '30 days'")
    assert sandbox_sweep.sweep(db, memory, r) == sandbox_sweep.SweepResult(0, 0, 0)
    assert _one(db, "SELECT count(*) FROM sandboxes WHERE state <> 'ready'") == (0,)


def test_an_unclaimed_warm_sandbox_past_its_day_is_swept(
    db: psycopg.Connection, r: redis.Redis, memory: FlakyDeleteMemory, config: Config
) -> None:
    from dv_api import sandboxes

    assert sandboxes.refill_one(db, memory, config)
    (sbx, bank) = _one(db, "SELECT sandbox_id, bank_id FROM sandboxes WHERE kind = 'visitor'")
    _idle(db, sbx, config)
    assert sandbox_sweep.sweep(db, memory, r).deleted == 1
    assert bank not in memory.banks


# ---------------------------------------------------------------------------
# Failures are retried and never keep a sandbox alive
# ---------------------------------------------------------------------------


def test_a_failed_bank_delete_still_expires_the_sandbox_and_is_retried(
    visit: Visit, db: psycopg.Connection, r: redis.Redis, memory: FlakyDeleteMemory, config: Config
) -> None:
    browser = visit()
    cookie = browser.post(SESSION).cookies["dv_session"]
    sbx, bank, _ = _sandbox_of(db, cookie)
    _use(db, r, sbx)
    _idle(db, sbx, config)
    memory.delete_fails = True

    assert sandbox_sweep.sweep(db, memory, r) == sandbox_sweep.SweepResult(1, 0, 1)
    assert _sandbox_of(db, cookie)[2] == "expiring"
    assert bank in memory.banks
    assert set(_counts(db, sbx).values()) == {0}  # the rows are gone already
    # The visitor is not held up by Hindsight.
    assert browser.get(EVENTS, headers={"Cookie": f"dv_session={cookie}"}).status_code == 404
    memory.delete_fails = False
    assert browser.post(SESSION, headers={"Cookie": f"dv_session={cookie}"}).status_code == 200

    assert sandbox_sweep.sweep(db, memory, r) == sandbox_sweep.SweepResult(0, 1, 0)
    assert _sandbox_of(db, cookie)[2] == "deleted"
    assert bank not in memory.banks


def test_a_redis_failure_leaves_the_sandbox_expiring_for_the_next_sweep(
    visit: Visit, db: psycopg.Connection, r: redis.Redis, memory: FlakyDeleteMemory, config: Config
) -> None:
    cookie = visit().post(SESSION).cookies["dv_session"]
    sbx, bank, _ = _sandbox_of(db, cookie)
    _use(db, r, sbx)
    _idle(db, sbx, config)
    down = redis.Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.2)

    assert sandbox_sweep.sweep(db, memory, down) == sandbox_sweep.SweepResult(1, 0, 1)
    assert _sandbox_of(db, cookie)[2] == "expiring"
    assert bank in memory.banks  # deleted only after the stream, so nothing is left half done

    assert sandbox_sweep.sweep(db, memory, r).deleted == 1
    assert not r.exists(outbox.stream_key(sbx)) and bank not in memory.banks


def test_unpublished_events_cannot_recreate_the_deleted_stream(
    visit: Visit, db: psycopg.Connection, r: redis.Redis, memory: FlakyDeleteMemory, config: Config
) -> None:
    sbx = _sandbox_of(db, visit().post(SESSION).cookies["dv_session"])[0]
    with db.transaction():
        outbox.write_event(
            db, sbx, "usage.updated", transaction_id=uuid.uuid4(), origin="system", payload={}
        )
    _idle(db, sbx, config)
    sandbox_sweep.sweep(db, memory, r)
    assert outbox.sweep(db, r) == 0
    assert not r.exists(outbox.stream_key(sbx))


# ---------------------------------------------------------------------------
# The process
# ---------------------------------------------------------------------------


def _eventually(check: Callable[[], bool], timeout: float = 5) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.02)


def test_sweep_process_sweeps_at_startup_and_stops(
    visit: Visit, db: psycopg.Connection, r: redis.Redis, memory: FlakyDeleteMemory, config: Config
) -> None:
    sbx = _sandbox_of(db, visit().post(SESSION).cookies["dv_session"])[0]
    _idle(db, sbx, config)
    stop = threading.Event()
    thread = threading.Thread(target=sandbox_sweep.run, args=(memory, config, r, stop))
    thread.start()
    state = "SELECT state::text FROM sandboxes WHERE sandbox_id = %s"
    try:
        _eventually(lambda: _one(db, state, sbx) == ("deleted",))
    finally:
        stop.set()
        thread.join(5)
    assert not thread.is_alive()


def test_sweep_process_survives_a_database_outage(
    r: redis.Redis, memory: FlakyDeleteMemory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    assert sandbox_sweep.step(memory, r) is None
