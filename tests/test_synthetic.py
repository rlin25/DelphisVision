"""Drill C8 (DV-076): "fail the synthetic check twice in a row".

Expected (``ACCEPTANCE.md`` Script C): the alert fires; the public page switches to "demo is
resting"; it recovers automatically after a pass.

The synthetic message runs through the real ``process_message`` in the hidden sandbox, against
real Postgres and Redis, with Hindsight faked at the ``MemoryLayer`` protocol and the classifier
answered from a recorded reply. No model tokens are spent. A failing run is a classifier that has
no reply for the message (the provider is broken).
"""

import json
import os
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest
import redis
from config_values import CONTRACT, ENV
from drift.contract_tools import ContractClient

from dv_api.classifier import RecordedModelClient
from dv_api.config import load_config
from dv_api.db.migrate import migrate
from dv_api.main import app
from dv_api.memory import BankConfig, InMemoryMemoryLayer
from dv_api.seed import load_moment, load_seed
from dv_api.synthetic import (
    ALERT_WEBHOOK_ENV,
    LOCK_KEY,
    STATE_KEY,
    Alert,
    FanOutAlerter,
    LogAlerter,
    WebhookAlerter,
    alerter_from_env,
    bank_id,
    check_and_record,
    read_state,
    record_outcome,
)
from dv_api.worker.app import SYNTHETIC_INTERVAL_SECONDS, SYNTHETIC_TASK_NAME, make_app
from dv_api.worker.process import WorkerDeps

REPO = Path(__file__).resolve().parent.parent
SEED = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
CLOCK = load_moment({"SEED_CLOCK": "2026-12-02"})
CONFIG = load_config(CONTRACT, ENV)
FIXTURE = REPO / "tests" / "fixtures" / "worker" / "synthetic_revision.json"
SESSION = "/delphisvision/api/v1/session"
HEALTH = "/delphisvision/api/v1/health"


class FakeAlerter:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[Alert] = []
        self.fail = fail

    def send(self, alert: Alert) -> None:
        if self.fail:
            raise OSError("channel down")
        self.sent.append(alert)


@pytest.fixture
def r() -> Iterator[redis.Redis]:
    url = os.environ.get("REDIS_URL")
    if not url:
        pytest.skip("REDIS_URL not set; run `make test` for Redis tests")
    client = redis.Redis.from_url(url)
    client.delete(STATE_KEY, LOCK_KEY)
    yield client
    client.delete(STATE_KEY, LOCK_KEY)
    client.close()


@pytest.fixture
def db(db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[psycopg.Connection]:
    monkeypatch.setenv("DATABASE_URL", db_url)
    with psycopg.connect(db_url, autocommit=True) as c:
        migrate(c)
        load_seed(c, SEED, now=CLOCK)
        yield c


@pytest.fixture
def memory() -> InMemoryMemoryLayer:
    m = InMemoryMemoryLayer()
    m.create_bank(CONFIG.seed.seed_bank_id, BankConfig())
    return m


def deps(memory: InMemoryMemoryLayer, r: redis.Redis, *, working: bool = True) -> WorkerDeps:
    client = RecordedModelClient.from_files(FIXTURE) if working else RecordedModelClient([])
    return WorkerDeps(config=CONFIG, memory=memory, client=client, redis=r)


@pytest.fixture
def browser(
    db: psycopg.Connection, config_env: None, memory: InMemoryMemoryLayer
) -> Iterator[ContractClient]:
    with ContractClient(app, base_url="https://app.test", client=("172.18.0.9", 40000)) as c:
        app.state.memory = memory
        yield c


def one(conn: psycopg.Connection, sql: str, *params: object) -> tuple[Any, ...]:
    row = conn.execute(sql, params).fetchone()
    assert row is not None
    return tuple(row)


def synthetic_sandbox(conn: psycopg.Connection) -> UUID:
    return one(conn, "SELECT sandbox_id FROM sandboxes WHERE kind = 'synthetic'")[0]


# ---------------------------------------------------------------------------
# A passing check
# ---------------------------------------------------------------------------


def test_check_runs_the_real_pipeline_in_a_hidden_sandbox(
    db: psycopg.Connection, memory: InMemoryMemoryLayer, r: redis.Redis
) -> None:
    alerter = FakeAlerter()
    state = check_and_record(db, deps(memory, r), r, alerter)
    assert state is not None and state.ok and state.failures == 0
    assert alerter.sent == []
    assert r.exists(LOCK_KEY) == 0

    sandbox = synthetic_sandbox(db)
    assert one(
        db, "SELECT state::text, expires_at FROM sandboxes WHERE sandbox_id = %s", sandbox
    ) == (
        "ready",
        None,
    )
    # hidden: no session can reach it; its bank was cloned from the seed bank
    assert one(db, "SELECT count(*) FROM sessions WHERE sandbox_id = %s", sandbox) == (0,)
    assert memory.banks[bank_id(CONFIG)] is not None
    # the message went through classify and ghost creation, and the ghost was rejected
    assert one(
        db, "SELECT source::text, status::text, label FROM messages WHERE sandbox_id = %s", sandbox
    ) == ("synthetic", "processed", "revision")
    assert one(
        db, "SELECT status::text, resolved_by FROM ghosts WHERE sandbox_id = %s", sandbox
    ) == ("rejected", "system")
    # the graph never changed: D-004 is still on its seed version
    seed_version = one(
        db,
        "SELECT d.current_version FROM decisions d JOIN sandboxes b USING (sandbox_id)"
        " WHERE b.kind = 'seed' AND d.decision_id = 'D-004'",
    )
    assert (
        one(
            db,
            "SELECT current_version FROM decisions WHERE sandbox_id = %s AND decision_id = 'D-004'",
            sandbox,
        )
        == seed_version
    )
    # not counted in the budget (monitoring.counted_in_budget is false)
    assert CONFIG.monitoring.counted_in_budget is False
    assert one(db, "SELECT kind, counted FROM usage_ledger WHERE sandbox_id = %s", sandbox) == (
        "classify",
        False,
    )


def test_each_run_starts_from_the_seed_again(
    db: psycopg.Connection, memory: InMemoryMemoryLayer, r: redis.Redis
) -> None:
    for _ in range(3):
        state = check_and_record(db, deps(memory, r), r, FakeAlerter())
        assert state is not None and state.ok
    sandbox = synthetic_sandbox(db)
    assert one(db, "SELECT count(*) FROM sandboxes WHERE kind = 'synthetic'") == (1,)
    assert one(db, "SELECT count(*) FROM messages WHERE sandbox_id = %s", sandbox) == (1,)
    assert one(db, "SELECT count(*) FROM ghosts WHERE sandbox_id = %s", sandbox) == (1,)
    seed_rows = one(
        db,
        "SELECT count(*) FROM decisions d JOIN sandboxes b USING (sandbox_id)"
        " WHERE b.kind = 'seed'",
    )
    assert one(db, "SELECT count(*) FROM decisions WHERE sandbox_id = %s", sandbox) == seed_rows


def test_a_running_check_is_not_doubled(
    db: psycopg.Connection, memory: InMemoryMemoryLayer, r: redis.Redis
) -> None:
    r.set(LOCK_KEY, "1")
    assert check_and_record(db, deps(memory, r), r, FakeAlerter()) is None
    assert read_state(r) is None


def test_beat_runs_the_check_at_the_configured_interval() -> None:
    assert SYNTHETIC_INTERVAL_SECONDS == CONFIG.monitoring.synthetic_interval_seconds
    schedule = make_app("redis://unused").conf.beat_schedule["synthetic-check"]
    assert schedule == {"task": SYNTHETIC_TASK_NAME, "schedule": SYNTHETIC_INTERVAL_SECONDS}


# ---------------------------------------------------------------------------
# C8: fail the synthetic check twice in a row
# ---------------------------------------------------------------------------


def test_c8_two_failures_alert_and_rest_the_demo_then_a_pass_recovers(
    db: psycopg.Connection, memory: InMemoryMemoryLayer, r: redis.Redis, browser: ContractClient
) -> None:
    alerter = FakeAlerter()
    returning = ContractClient(app, base_url="https://app.test", client=("172.18.0.9", 40000))
    returning.portal = browser.portal
    assert returning.post(SESSION).status_code == 200  # a visitor already in the demo

    first = check_and_record(db, deps(memory, r, working=False), r, alerter)
    assert first is not None and (first.ok, first.failures) == (False, 1)
    assert alerter.sent == []
    health = browser.get(HEALTH).json()
    assert (health["demo_state"], health["last_synthetic_ok"]) == ("live", False)

    second = check_and_record(db, deps(memory, r, working=False), r, alerter)
    assert second is not None and second.failures == 2
    # the alert fires
    assert [a.kind for a in alerter.sent] == ["failing"]
    assert "2 times in a row" in alerter.sent[0].text
    # the page switches to "demo is resting"
    health = browser.get(HEALTH).json()
    assert (health["demo_state"], health["last_synthetic_ok"]) == ("resting", False)
    assert datetime.fromisoformat(health["last_synthetic_check"]) == second.checked_at
    refused = browser.post(SESSION)
    assert (refused.status_code, refused.json()["code"]) == (503, "resting")
    resumed = returning.post(SESSION)
    assert (resumed.status_code, resumed.json()["demo_state"]) == (200, "resting")

    # a third failure does not alert again
    check_and_record(db, deps(memory, r, working=False), r, alerter)
    assert len(alerter.sent) == 1

    # recovers automatically after a pass
    passed = check_and_record(db, deps(memory, r), r, alerter)
    assert passed is not None and (passed.ok, passed.failures) == (True, 0)
    assert [a.kind for a in alerter.sent] == ["failing", "recovered"]
    health = browser.get(HEALTH).json()
    assert (health["demo_state"], health["last_synthetic_ok"]) == ("live", True)
    fresh = browser.post(SESSION)
    assert (fresh.status_code, fresh.json()["demo_state"]) == (200, "live")
    returning.close()


def test_c8_failed_checks_spend_nothing_from_the_budget(
    db: psycopg.Connection, memory: InMemoryMemoryLayer, r: redis.Redis
) -> None:
    check_and_record(db, deps(memory, r, working=False), r, FakeAlerter())
    assert one(db, "SELECT count(*) FROM usage_ledger WHERE counted") == (0,)


def test_c8_an_alert_that_could_not_be_sent_is_tried_on_the_next_failure(r: redis.Redis) -> None:
    down = FakeAlerter(fail=True)
    record_outcome(r, CONFIG.monitoring, down, ok=False)
    state = record_outcome(r, CONFIG.monitoring, down, ok=False)
    assert state.resting(CONFIG.monitoring) and not state.alerted
    up = FakeAlerter()
    state = record_outcome(r, CONFIG.monitoring, up, ok=False)
    assert state.alerted and [a.kind for a in up.sent] == ["failing"]


def test_c8_health_leaves_synthetic_fields_out_before_the_first_check(
    browser: ContractClient, r: redis.Redis
) -> None:
    health = browser.get(HEALTH).json()
    assert "last_synthetic_check" not in health and "last_synthetic_ok" not in health
    assert health["demo_state"] == "live"


# ---------------------------------------------------------------------------
# Alert channels
# ---------------------------------------------------------------------------


def test_alerts_go_to_the_log_without_a_webhook(caplog: pytest.LogCaptureFixture) -> None:
    alerter = alerter_from_env({})
    assert isinstance(alerter, LogAlerter)
    with caplog.at_level("ERROR"):
        alerter.send(Alert("failing", "boom"))
    assert "ALERT synthetic check failing: boom" in caplog.text


def test_webhook_alerter_posts_json(monkeypatch: pytest.MonkeyPatch) -> None:
    received: list[dict[str, Any]] = []

    class Hook(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - http.server API
            received.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Hook)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    no_proxy = ",".join(filter(None, [os.environ.get("NO_PROXY"), "127.0.0.1", "localhost"]))
    monkeypatch.setenv("NO_PROXY", no_proxy)
    monkeypatch.setenv("no_proxy", no_proxy)
    try:
        url = f"http://127.0.0.1:{server.server_port}/hook"
        alerter = alerter_from_env({ALERT_WEBHOOK_ENV: url})
        assert isinstance(alerter, FanOutAlerter)
        alerter.send(Alert("failing", "the synthetic check failed"))
    finally:
        server.shutdown()
        server.server_close()
    assert received == [{"text": "Delphi's Vision: the synthetic check failed"}]


def test_webhook_failure_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(OSError):
        WebhookAlerter("http://127.0.0.1:9/hook", timeout=1).send(Alert("failing", "x"))


def test_state_round_trips(r: redis.Redis) -> None:
    now = datetime(2026, 12, 2, 9, 30, tzinfo=UTC)
    state = record_outcome(r, CONFIG.monitoring, FakeAlerter(), ok=True, now=now, detail="ok")
    assert read_state(r) == state
