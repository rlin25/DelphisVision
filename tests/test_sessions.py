"""``POST /v1/session`` and sandbox provisioning (DV-021).

The real app against the real Postgres and Redis that ``make test`` provides. Hindsight is the
in-memory fake, whose clones can be slowed down or made to fail. Every response is checked against
``contracts/openapi.yaml`` by ``ContractClient``.
"""

import hashlib
import json
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg
import pytest
import redis.asyncio as aioredis
from config_values import CONTRACT, ENV
from drift.contract_tools import ContractClient

from dv_api import sandboxes, sessions, warm_pool
from dv_api.config import Config, ConfigError, load_config
from dv_api.db.migrate import migrate
from dv_api.main import app
from dv_api.memory import BankConfig, InMemoryMemoryLayer, MemoryLayerError
from dv_api.seed import load_moment, load_seed

REPO = Path(__file__).resolve().parents[1]
SEED = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
SESSION = "/delphisvision/api/v1/session"
COPIED = (
    "people",
    "decisions",
    "decision_versions",
    "decision_people",
    "decision_edges",
    "decision_evidence",
)


class SlowCloneMemory(InMemoryMemoryLayer):
    """Clones take ``alone`` seconds plus ``contention`` per other clone in flight."""

    def __init__(self, alone: float = 0, contention: float = 0) -> None:
        super().__init__()
        self.alone = alone
        self.contention = contention
        self.clones = 0
        self._inflight = 0
        self._count_lock = threading.Lock()

    def clone_bank(self, source_bank_id: str, target_bank_id: str) -> None:
        with self._count_lock:
            self.clones += 1
            self._inflight += 1
            delay = self.alone + self.contention * (self._inflight - 1)
        try:
            time.sleep(delay)
            super().clone_bank(source_bank_id, target_bank_id)
        finally:
            with self._count_lock:
                self._inflight -= 1


class PartialCloneMemory(InMemoryMemoryLayer):
    """A clone that fails after the target bank already exists."""

    def clone_bank(self, source_bank_id: str, target_bank_id: str) -> None:
        super().clone_bank(source_bank_id, target_bank_id)
        raise MemoryLayerError("timeout", "injected after the bank was created")


def _with(config: Config, section: str, **changes: object) -> Config:
    part = getattr(config, section).model_copy(update=changes)
    return config.model_copy(update={section: part})


def _eventually(check: Callable[[], bool], timeout: float = 5) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.02)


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


def _memory(memory: InMemoryMemoryLayer) -> InMemoryMemoryLayer:
    memory.create_bank("dv-seed", BankConfig())
    return memory


@pytest.fixture
def memory() -> InMemoryMemoryLayer:
    return _memory(SlowCloneMemory())


class Visit:
    """Opens browsers on the running app. Each has its own cookie jar; all share the app's one
    event loop, as behind uvicorn (the app's async Redis client belongs to that loop)."""

    def __init__(self, server: ContractClient) -> None:
        self._server = server

    def __call__(self, peer: str = "172.18.0.9", forwarded: str = "203.0.113.7") -> ContractClient:
        """A browser whose requests reach the API from ``peer`` (Caddy, unless given)."""
        browser = ContractClient(
            app,
            base_url="https://app.test",
            headers={"X-Forwarded-For": forwarded},
            client=(peer, 40000),
        )
        browser.portal = self._server.portal
        return browser


@pytest.fixture
def visit(db: psycopg.Connection, config_env: None, memory: InMemoryMemoryLayer) -> Iterator[Visit]:
    with ContractClient(app) as server:  # runs the app's startup and shutdown
        app.state.memory = memory
        yield Visit(server)


def _one(conn: psycopg.Connection, sql: str, *params: object) -> tuple:
    row = conn.execute(sql, params).fetchone()
    assert row is not None
    return row


def _contents(conn: psycopg.Connection, table: str, sandbox_id: uuid.UUID) -> list[str]:
    """Every column of the sandbox's rows except the sandbox ID itself."""
    rows = conn.execute(
        f"SELECT (to_jsonb(t) - 'sandbox_id')::text FROM {table} t WHERE sandbox_id = %s",
        (sandbox_id,),
    )
    return sorted(r[0] for r in rows)


# ---------------------------------------------------------------------------
# A new visitor
# ---------------------------------------------------------------------------


def test_new_visitor_gets_a_ready_sandbox_and_a_scoped_cookie(
    visit: Visit, db: psycopg.Connection, memory: InMemoryMemoryLayer
) -> None:
    response = visit().post(SESSION)

    assert response.status_code == 200
    body = response.json()
    assert body["demo_state"] == "live"
    assert body["suggested_prompts"][0] == "Actually, let's push the launch back a month"
    assert len(body["suggested_prompts"]) == 6
    assert body["usage"] == {
        "used_usd": 0,
        "limit_usd": 0.15,
        "fraction_used": 0,
        "state": "ok",
        "global_state": "ok",
    }

    session_id = uuid.UUID(response.cookies["dv_session"])
    sbx, state, bank, ttl = _one(
        db,
        "SELECT b.sandbox_id, b.state::text, b.bank_id, extract(epoch FROM b.expires_at - now())"
        " FROM sessions s JOIN sandboxes b USING (sandbox_id)"
        " WHERE s.session_id = %s AND b.kind = 'visitor'",
        session_id,
    )
    assert state == "ready"
    assert bank == f"dv-{sbx}"
    assert bank in memory.banks
    assert 3590 < ttl <= 3600

    cookie = response.headers["set-cookie"].lower()
    attributes = {part.strip() for part in cookie.split(";")[1:]}
    assert {"httponly", "secure", "samesite=lax", "path=/delphisvision"} <= attributes
    assert "max-age=86400" in attributes


def test_provisioning_copies_every_seed_row_and_leaves_the_seed_alone(
    visit: Visit, db: psycopg.Connection
) -> None:
    (seed, seq) = _one(db, "SELECT sandbox_id, decision_seq FROM sandboxes WHERE kind = 'seed'")
    before = {table: _contents(db, table, seed) for table in COPIED}

    assert visit().post(SESSION).status_code == 200

    (copy, copy_seq) = _one(
        db, "SELECT sandbox_id, decision_seq FROM sandboxes WHERE kind = 'visitor'"
    )
    assert copy_seq == seq == 25
    for table in COPIED:
        assert before[table], table
        assert _contents(db, table, copy) == before[table], table
        assert _contents(db, table, seed) == before[table], table


def test_raw_ip_is_never_stored(visit: Visit, db: psycopg.Connection) -> None:
    visit(forwarded="203.0.113.7").post(SESSION)
    visit(forwarded="203.0.113.7").post(SESSION)
    visit(forwarded="203.0.113.8").post(SESSION)
    hashes = [r[0] for r in db.execute("SELECT ip_hash FROM sessions ORDER BY created_at")]
    assert hashes[0] == hashes[1] != hashes[2]
    assert all(len(h) == 64 and "203" not in h[:3] for h in hashes)

    assert hashes[0] != hashlib.sha256(b"203.0.113.7").hexdigest()  # salted


# ---------------------------------------------------------------------------
# Resume
# ---------------------------------------------------------------------------


def test_second_call_reuses_the_sandbox(
    visit: Visit, db: psycopg.Connection, memory: SlowCloneMemory
) -> None:
    browser = visit()
    first = browser.post(SESSION)
    db.execute("UPDATE sessions SET last_seen_at = now() - interval '5 minutes'")
    second = browser.post(SESSION)

    assert second.status_code == 200
    assert second.cookies["dv_session"] == first.cookies["dv_session"]
    assert second.json()["sandbox_expires_at"] == first.json()["sandbox_expires_at"]
    assert _one(db, "SELECT count(*) FROM sandboxes WHERE kind = 'visitor'") == (1,)
    assert memory.clones == 1
    assert _one(db, "SELECT now() - last_seen_at < interval '1 minute' FROM sessions") == (True,)


def test_resume_works_while_the_memory_layer_is_down(
    visit: Visit, memory: InMemoryMemoryLayer
) -> None:
    browser = visit()
    assert browser.post(SESSION).status_code == 200
    memory.fail = "unreachable"
    assert browser.post(SESSION).status_code == 200


@pytest.mark.parametrize(
    "ended", ["expires_at = now() - interval '1 second'", "state = 'expiring'", "state = 'deleted'"]
)
def test_an_ended_sandbox_is_replaced(visit: Visit, db: psycopg.Connection, ended: str) -> None:
    browser = visit()
    first = browser.post(SESSION).cookies["dv_session"]
    db.execute(f"UPDATE sandboxes SET {ended} WHERE kind = 'visitor'")
    response = browser.post(SESSION)
    assert response.status_code == 200
    assert response.cookies["dv_session"] != first
    assert _one(db, "SELECT count(*) FROM sessions") == (2,)


@pytest.mark.parametrize("value", ["not-a-uuid", "00000000-0000-4000-8000-000000000000"])
def test_an_unknown_cookie_starts_a_new_session(visit: Visit, value: str) -> None:
    browser = visit()
    response = browser.post(SESSION, headers={"Cookie": f"dv_session={value}"})
    assert response.status_code == 200
    assert response.cookies["dv_session"] != value


def test_resume_reports_the_sessions_spend(visit: Visit, db: psycopg.Connection) -> None:
    browser = visit()
    browser.post(SESSION)
    for spent, state in ((0.11, "ok"), (0.12, "near_cap"), (0.15, "at_capacity")):
        # The meter sums the session's counted usage_ledger rows (DV-025).
        db.execute("DELETE FROM usage_ledger")
        db.execute(
            "INSERT INTO usage_ledger (session_id, kind, cost_usd)"
            " SELECT session_id, 'classify', %s FROM sessions",
            (spent,),
        )
        usage = browser.post(SESSION).json()["usage"]
        assert (usage["used_usd"], usage["state"]) == (spent, state)
        assert usage["fraction_used"] == pytest.approx(spent / 0.15)


def test_usage_reports_the_global_daily_cap(visit: Visit, db: psycopg.Connection) -> None:
    browser = visit()
    add = (
        "INSERT INTO usage_ledger (kind, cost_usd, counted, created_at)"
        " VALUES ('classify', %s, %s, now() - %s * interval '1 day')"
    )
    db.execute(add, (4.99, True, 0))
    db.execute(add, (9, False, 0))  # failed attempts and synthetic checks do not count
    db.execute(add, (9, True, 1))  # yesterday
    assert browser.post(SESSION).json()["usage"]["global_state"] == "ok"
    db.execute(add, (0.01, True, 0))
    # Viewing keeps working at the cap, so the session itself still resumes.
    assert browser.post(SESSION).json()["usage"]["global_state"] == "at_capacity"


# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------


def test_sixth_new_session_from_one_address_in_an_hour_is_refused(
    visit: Visit, db: psycopg.Connection
) -> None:
    browsers = [visit() for _ in range(5)]
    for browser in browsers:
        assert browser.post(SESSION).status_code == 200
    # The limit counts sessions started, not sandboxes still open.
    db.execute("UPDATE sandboxes SET state = 'deleted' WHERE kind = 'visitor'")
    db.execute("UPDATE sessions SET created_at = created_at - interval '50 minutes'")

    refused = visit().post(SESSION)
    assert refused.status_code == 429
    assert refused.json()["code"] == "session_limit"
    assert 590 < refused.json()["retry_after_seconds"] <= 600
    assert "set-cookie" not in refused.headers

    assert visit(forwarded="203.0.113.99").post(SESSION).status_code == 200
    db.execute("UPDATE sessions SET created_at = created_at - interval '10 minutes'")
    assert visit().post(SESSION).status_code == 200


def test_resuming_does_not_count_against_the_address(visit: Visit) -> None:
    browser = visit()
    for _ in range(7):
        assert browser.post(SESSION).status_code == 200


def test_simultaneous_requests_cannot_exceed_the_address_limit(visit: Visit) -> None:
    with ThreadPoolExecutor(8) as pool:
        statuses = list(pool.map(lambda _: visit().post(SESSION).status_code, range(8)))
    assert sorted(statuses) == [200] * 5 + [429] * 3


@pytest.mark.parametrize(
    ("peer", "spoofed"),
    [
        ("172.18.0.9", "198.51.100.{n}, 203.0.113.7"),  # Caddy appends the real address last
        ("8.8.8.8", "198.51.100.{n}"),  # not from our proxy: the header is ignored
        ("172.18.0.9", "2001:db8:1:2::{n}"),  # one IPv6 network is one visitor
    ],
)
def test_a_visitor_cannot_dodge_the_limit_by_varying_the_address(
    visit: Visit, peer: str, spoofed: str
) -> None:
    statuses = [visit(peer, spoofed.format(n=n + 1)).post(SESSION).status_code for n in range(6)]
    assert statuses == [200] * 5 + [429]


def test_demo_is_at_capacity_with_six_active_visitors(visit: Visit, db: psycopg.Connection) -> None:
    for n in range(6):
        assert visit(forwarded=f"203.0.113.{n}").post(SESSION).status_code == 200
    refused = visit(forwarded="203.0.113.50").post(SESSION)
    assert (refused.status_code, refused.json()["code"]) == (429, "at_capacity")
    assert _one(db, "SELECT count(*) FROM sessions") == (6,)

    db.execute(
        "UPDATE sandboxes SET expires_at = now() WHERE sandbox_id ="
        " (SELECT sandbox_id FROM sessions LIMIT 1)"
    )
    assert visit(forwarded="203.0.113.50").post(SESSION).status_code == 200


# ---------------------------------------------------------------------------
# Provisioning failures
# ---------------------------------------------------------------------------


def _assert_rolled_back(db: psycopg.Connection) -> None:
    """The sandbox is marked deleted, its rows are gone and the address is not charged."""
    sbx, state = _one(db, "SELECT sandbox_id, state::text FROM sandboxes WHERE kind = 'visitor'")
    assert state == "deleted"
    assert {table: _contents(db, table, sbx) for table in COPIED} == {t: [] for t in COPIED}
    assert _one(db, "SELECT count(*) FROM sessions") == (0,)


def test_clone_failure_shows_resting_and_removes_the_partial_sandbox(
    visit: Visit, db: psycopg.Connection
) -> None:
    memory = app.state.memory = _memory(PartialCloneMemory())
    response = visit().post(SESSION)
    assert (response.status_code, response.json()["code"]) == (503, "resting")
    assert "set-cookie" not in response.headers
    _assert_rolled_back(db)
    _eventually(lambda: set(memory.banks) == {"dv-seed"})


def test_row_copy_failure_shows_resting_and_removes_the_cloned_bank(
    visit: Visit, db: psycopg.Connection, memory: SlowCloneMemory
) -> None:
    db.execute("DELETE FROM sandboxes WHERE kind = 'seed'")  # the seed was never loaded
    response = visit().post(SESSION)
    assert (response.status_code, response.json()["code"]) == (503, "resting")
    _assert_rolled_back(db)
    _eventually(lambda: memory.clones == 1 and set(memory.banks) == {"dv-seed"})


def test_a_clone_past_the_deadline_is_abandoned_and_deleted_when_it_lands(
    visit: Visit, db: psycopg.Connection, config: Config
) -> None:
    memory = app.state.memory = _memory(SlowCloneMemory(alone=1))
    app.state.config = _with(config, "sandbox", provision_timeout_seconds=0.3)
    started = time.monotonic()
    response = visit().post(SESSION)
    assert (response.status_code, response.json()["code"]) == (503, "resting")
    assert time.monotonic() - started < 0.9, "the visitor waited past the deadline"
    _assert_rolled_back(db)
    time.sleep(1)
    _eventually(lambda: memory._inflight == 0 and set(memory.banks) == {"dv-seed"})


def test_database_outage_is_a_503(visit: Visit, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    response = visit().post(SESSION)
    assert (response.status_code, response.json()["code"]) == (503, "unavailable")


def test_redis_outage_refuses_new_visitors_but_not_returning_ones(visit: Visit) -> None:
    returning = visit()
    assert returning.post(SESSION).status_code == 200
    real = app.state.redis
    app.state.redis = aioredis.Redis.from_url("redis://127.0.0.1:1/0")
    try:
        refused = visit().post(SESSION)
        assert (refused.status_code, refused.json()["code"]) == (503, "unavailable")
        assert returning.post(SESSION).status_code == 200
    finally:
        app.state.redis = real  # the app closes its own client when it shuts down


# ---------------------------------------------------------------------------
# Warm pool
# ---------------------------------------------------------------------------


def _fill(db: psycopg.Connection, memory: InMemoryMemoryLayer, config: Config) -> int:
    filled = 0
    while sandboxes.refill_one(db, memory, config):
        filled += 1
    return filled


def test_pool_fills_to_its_size_and_a_visitor_claims_one_without_cloning(
    visit: Visit, db: psycopg.Connection, memory: SlowCloneMemory, config: Config
) -> None:
    assert _fill(db, memory, config) == 3
    memory.fail = "unreachable"  # a warm sandbox needs nothing from Hindsight

    response = visit().post(SESSION)

    assert response.status_code == 200
    assert memory.clones == 3
    sbx, ttl = _one(
        db,
        "SELECT sandbox_id, extract(epoch FROM expires_at - now())"
        " FROM sandboxes JOIN sessions USING (sandbox_id)",
    )
    assert f"dv-{sbx}" in memory.banks
    assert len(_contents(db, "decision_versions", sbx)) == 32
    assert 3590 < ttl <= 3600, "the idle hour starts when the visitor arrives"

    memory.fail = None
    assert _fill(db, memory, config) == 1


def test_two_visitors_never_claim_the_same_warm_sandbox(
    visit: Visit, db: psycopg.Connection, memory: SlowCloneMemory, config: Config
) -> None:
    _fill(db, memory, config)
    with ThreadPoolExecutor(5) as pool:
        replies = list(pool.map(lambda _: visit().post(SESSION), range(5)))
    assert [r.status_code for r in replies] == [200] * 5
    assert _one(db, "SELECT count(DISTINCT sandbox_id) FROM sessions") == (5,)
    assert memory.clones == 5  # three warm, two cold


def test_warm_sandboxes_do_not_use_up_visitor_capacity(
    visit: Visit, db: psycopg.Connection, memory: SlowCloneMemory, config: Config
) -> None:
    for n in range(6):
        _fill(db, memory, config)
        assert visit(forwarded=f"203.0.113.{n}").post(SESSION).status_code == 200


def test_pool_is_off_when_its_size_is_zero(
    db: psycopg.Connection, memory: SlowCloneMemory, config: Config
) -> None:
    clone = config.hindsight.clone.model_copy(update={"warm_pool_size": 0})
    assert not sandboxes.refill_one(db, memory, _with(config, "hindsight", clone=clone))
    assert memory.clones == 0


def test_an_expired_warm_sandbox_is_not_handed_out(
    visit: Visit, db: psycopg.Connection, memory: SlowCloneMemory, config: Config
) -> None:
    sandboxes.refill_one(db, memory, config)
    db.execute("UPDATE sandboxes SET expires_at = now() WHERE kind = 'visitor'")
    assert visit().post(SESSION).status_code == 200
    assert memory.clones == 2


def test_pool_waits_while_a_visitor_is_being_provisioned(
    visit: Visit, db: psycopg.Connection, config: Config
) -> None:
    memory = app.state.memory = _memory(SlowCloneMemory(alone=0.5))
    with ThreadPoolExecutor(1) as pool:
        reply = pool.submit(visit().post, SESSION)
        _eventually(lambda: memory.clones == 1)
        assert not sandboxes.refill_one(db, memory, config)
        assert reply.result().status_code == 200
    assert sandboxes.refill_one(db, memory, config)


def test_failed_refill_is_cleaned_up_and_reported(db: psycopg.Connection, config: Config) -> None:
    memory = _memory(PartialCloneMemory())
    with pytest.raises(sandboxes.ProvisioningFailed):
        sandboxes.refill_one(db, memory, config)
    _assert_rolled_back(db)
    _eventually(lambda: set(memory.banks) == {"dv-seed"})


def test_sandboxes_stranded_by_a_crash_are_reaped(
    visit: Visit, db: psycopg.Connection, memory: InMemoryMemoryLayer
) -> None:
    """A process died between reserving a sandbox and finishing it."""
    visit().post(SESSION)
    db.execute(
        "UPDATE sandboxes SET state = 'provisioning', expires_at = now() + interval '1 minute'"
        " WHERE kind = 'visitor'"
    )
    assert sandboxes.reap_stranded(db, memory) == 0  # still within its time
    db.execute("UPDATE sandboxes SET expires_at = now() WHERE kind = 'visitor'")
    assert sandboxes.reap_stranded(db, memory) == 1
    _assert_rolled_back(db)
    assert set(memory.banks) == {"dv-seed"}


def test_pool_process_fills_reaps_and_stops(
    db: psycopg.Connection, db_url: str, memory: SlowCloneMemory, config: Config
) -> None:
    db.execute(
        "INSERT INTO sandboxes (kind, bank_id, expires_at) VALUES ('visitor', 'dv-old', now())"
    )
    stop = threading.Event()
    thread = threading.Thread(target=warm_pool.run, args=(memory, config, stop))
    thread.start()
    ready = "SELECT count(*) FROM sandboxes WHERE kind = 'visitor' AND state = 'ready'"
    try:
        _eventually(lambda: _one(db, ready) == (3,), timeout=10)
    finally:
        stop.set()
        thread.join(10)
    assert not thread.is_alive()
    assert _one(db, "SELECT state::text FROM sandboxes WHERE bank_id = 'dv-old'") == ("deleted",)


def test_pool_process_backs_off_after_a_failure_and_survives(
    db: psycopg.Connection, config: Config
) -> None:
    """Each clone costs model calls, so a failing pool must not retry at the polling pace."""
    memory = _memory(PartialCloneMemory())
    assert warm_pool.step(memory, config) == config.sandbox.sweep_seconds
    assert warm_pool.step(_memory(SlowCloneMemory()), config) < config.sandbox.sweep_seconds


def test_pool_process_survives_a_database_outage(
    memory: SlowCloneMemory, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    assert warm_pool.step(memory, config) == config.sandbox.sweep_seconds


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("content", [None, "{}", "not json"])
def test_an_unusable_seed_file_stops_startup_with_its_key(
    config: Config, tmp_path: Path, content: str | None
) -> None:
    path = tmp_path / "seed.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError, match="seed.path: cannot read suggested_prompts"):
        sessions.load_suggested_prompts(_with(config, "seed", path=str(path)))


# ---------------------------------------------------------------------------
# Done when: a new visitor is ready under 6 s p95
# ---------------------------------------------------------------------------


def test_a_full_house_arriving_at_once_is_ready_within_six_seconds(
    visit: Visit, db: psycopg.Connection, config: Config
) -> None:
    """Six visitors (the most allowed) at once, with clones as slow as the spike measured:
    2 s alone and 7 s with 5 at once (SPIKE S7). The real server is measured by DV-026."""
    memory = _memory(InMemoryMemoryLayer())
    _fill(db, memory, config)
    slow = app.state.memory = SlowCloneMemory(alone=2, contention=1.25)
    slow.banks = memory.banks

    def arrive(n: int) -> tuple[int, float]:
        started = time.monotonic()
        status = visit(forwarded=f"203.0.113.{n}").post(SESSION).status_code
        return status, time.monotonic() - started

    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(arrive, range(6)))
    assert [status for status, _ in results] == [200] * 6
    assert slow.clones == 3
    assert max(seconds for _, seconds in results) < 6
