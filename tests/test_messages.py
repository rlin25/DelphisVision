"""``POST /v1/messages`` (DV-022): scenarios S02 and S03 and golden case G28.

The real app against the real Postgres and Redis. Hindsight is the in-memory fake. The worker does
not exist yet (DV-033), so the enqueuer is a fake that records message IDs. Every response is
checked against ``contracts/openapi.yaml`` by ``ContractClient``.
"""

import asyncio
import json
import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
import redis.asyncio as aioredis
from config_values import CONTRACT, ENV
from drift.contract_tools import ContractClient

from dv_api import ratelimit
from dv_api.config import Config, load_config
from dv_api.db.migrate import migrate
from dv_api.enqueue import PROCESS_MESSAGE_TASK
from dv_api.main import app
from dv_api.memory import BankConfig, InMemoryMemoryLayer
from dv_api.seed import load_moment, load_seed

REPO = Path(__file__).resolve().parents[1]
SEED = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
GOLDEN = json.loads((REPO / "seed" / "golden-cases.json").read_text(encoding="utf-8"))
SESSION = "/delphisvision/api/v1/session"
MESSAGES = "/delphisvision/api/v1/messages"


class FakeEnqueuer:
    def __init__(self, fail: bool = False) -> None:
        self.queued: list[uuid.UUID] = []
        self.fail = fail

    def __call__(self, message_id: uuid.UUID) -> None:
        if self.fail:
            raise ConnectionError("broker down")
        self.queued.append(message_id)


@pytest.fixture
def config() -> Config:
    return load_config(CONTRACT, ENV)


@pytest.fixture
def db(db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[psycopg.Connection]:
    if not os.environ.get("REDIS_URL"):
        pytest.skip("REDIS_URL not set; run `make test` for Redis tests")
    monkeypatch.setenv("DATABASE_URL", db_url)
    with psycopg.connect(db_url, autocommit=True) as c:
        migrate(c)
        load_seed(c, SEED, now=load_moment({"SEED_CLOCK": "2026-12-02"}))
        yield c


@pytest.fixture
def enqueued() -> FakeEnqueuer:
    return FakeEnqueuer()


@pytest.fixture
def browser(
    db: psycopg.Connection, config_env: None, enqueued: FakeEnqueuer
) -> Iterator[ContractClient]:
    """A visitor with a session, on the running app."""
    with ContractClient(app, base_url="https://app.test", client=("172.18.0.9", 40000)) as client:
        memory = InMemoryMemoryLayer()
        memory.create_bank("dv-seed", BankConfig())
        app.state.memory = memory
        app.state.enqueue_message = enqueued
        client.headers["X-Forwarded-For"] = f"203.0.113.{uuid.uuid4().int % 250 + 1}"
        assert client.post(SESSION).status_code == 200
        yield client


def _message(text: str = "Actually, let's push the launch back a month", **changes: object) -> dict:
    body = {
        "source": "sim",
        "author_id": "visitor",
        "text": text,
        "transaction_id": str(uuid.uuid4()),
        "origin": "external",
    }
    return {**body, **changes}


def _count(db: psycopg.Connection, table: str) -> int:
    row = db.execute(f"SELECT count(*) FROM {table}").fetchone()
    assert row is not None
    return int(row[0])


def _scenario(scenario_id: str) -> dict:
    return next(c for c in GOLDEN["scenario_cases"] if c["id"] == scenario_id)


# ---------------------------------------------------------------------------
# Done when: S02, S03, G28
# ---------------------------------------------------------------------------


def test_s02_duplicate_delivery_stores_and_queues_once(
    browser: ContractClient, db: psycopg.Connection, enqueued: FakeEnqueuer
) -> None:
    assert _scenario("S02")["name"] == "Duplicate delivery"
    body = _message()

    first = browser.post(MESSAGES, json=body)
    second = browser.post(MESSAGES, json=body)

    assert first.status_code == 202
    assert first.json()["status"] == "queued"
    assert second.status_code == 200
    assert second.json()["message_id"] == first.json()["message_id"]
    assert _count(db, "messages") == 1
    # One enqueue means one process_message run: one ghost and one model call (DV-033).
    assert enqueued.queued == [uuid.UUID(first.json()["message_id"])]
    assert _count(db, "usage_ledger") == 0


def test_s03_system_origin_is_dropped(
    browser: ContractClient, db: psycopg.Connection, enqueued: FakeEnqueuer
) -> None:
    text = _scenario("S03")["steps"][0].split("text '", 1)[1].rstrip("'")
    assert text == "Proposed change: Public launch date"
    events_before = _count(db, "event_log")

    response = browser.post(MESSAGES, json=_message(text, origin="system"))

    assert response.status_code == 204
    assert response.content == b""
    assert _count(db, "messages") == 0
    assert _count(db, "usage_ledger") == 0
    assert _count(db, "event_log") == events_before
    assert enqueued.queued == []


def test_g28_oversize_message_is_rejected_at_ingest(
    browser: ContractClient, db: psycopg.Connection, enqueued: FakeEnqueuer
) -> None:
    case = next(c for c in GOLDEN["message_cases"] if c["id"] == "G28")
    text = case["text_generator"]["repeat"] * case["text_generator"]["times"]
    assert len(text) == 640 and case["expected_route"] == "reject_413"

    response = browser.post(MESSAGES, json=_message(text))

    assert response.status_code == 413
    assert response.json()["code"] == "too_long"
    assert _count(db, "messages") == 0
    assert _count(db, "usage_ledger") == 0
    assert enqueued.queued == []


# ---------------------------------------------------------------------------
# The rest of section 1 steps 1 to 5
# ---------------------------------------------------------------------------


def test_a_message_at_the_cap_is_accepted(
    browser: ContractClient, db: psycopg.Connection, enqueued: FakeEnqueuer
) -> None:
    response = browser.post(MESSAGES, json=_message("x" * 500))
    assert response.status_code == 202
    assert len(enqueued.queued) == 1
    row = db.execute("SELECT status::text, origin::text, source::text FROM messages").fetchone()
    assert row == ("queued", "external", "sim")


def test_a_message_extends_the_sandbox(browser: ContractClient, db: psycopg.Connection) -> None:
    db.execute(
        "UPDATE sandboxes SET expires_at = now() + interval '1 minute' WHERE kind = 'visitor'"
    )
    assert browser.post(MESSAGES, json=_message()).status_code == 202
    row = db.execute(
        "SELECT extract(epoch FROM expires_at - now()) FROM sandboxes WHERE kind = 'visitor'"
    ).fetchone()
    assert row is not None and 3590 < row[0] <= 3600


def test_no_session_is_a_404(db: psycopg.Connection, config_env: None) -> None:
    with ContractClient(app, base_url="https://app.test") as client:
        app.state.enqueue_message = FakeEnqueuer()
        response = client.post(MESSAGES, json=_message())
    assert (response.status_code, response.json()["code"]) == (404, "not_found")
    assert _count(db, "messages") == 0


def test_same_slack_ts_is_a_duplicate(browser: ContractClient, enqueued: FakeEnqueuer) -> None:
    first = browser.post(MESSAGES, json=_message(source="slack", slack_ts="1700000000.000100"))
    again = browser.post(MESSAGES, json=_message(source="slack", slack_ts="1700000000.000100"))
    assert (first.status_code, again.status_code) == (202, 200)
    assert again.json()["message_id"] == first.json()["message_id"]
    assert len(enqueued.queued) == 1


def test_per_minute_rate_limit(
    browser: ContractClient, db: psycopg.Connection, enqueued: FakeEnqueuer
) -> None:
    for _ in range(6):
        assert browser.post(MESSAGES, json=_message()).status_code == 202
    refused = browser.post(MESSAGES, json=_message())
    assert refused.status_code == 429
    assert refused.json()["code"] == "rate_limited"
    assert 1 <= refused.json()["retry_after_seconds"] <= 61
    assert _count(db, "messages") == 6
    assert len(enqueued.queued) == 6


def test_hourly_limit_and_refusals_are_not_counted(config: Config) -> None:
    url = os.environ.get("REDIS_URL")
    if not url:
        pytest.skip("REDIS_URL not set; run `make test` for Redis tests")
    asyncio.run(_hourly(aioredis.Redis.from_url(url), config))


async def _hourly(r: aioredis.Redis, config: Config) -> None:
    session = uuid.uuid4()
    start = 3600 * 1000  # the top of an hour
    try:
        for minute in range(40 // 6 + 1):
            for _ in range(6):
                await ratelimit.check_message_rate_limit(
                    r, session, config, now=start + 60 * minute
                )
        # 42 counted would exceed 40; the minute refusals in between were uncounted.
        assert await ratelimit.check_message_rate_limit(r, session, config, now=start + 60 * 6 + 1)
        wait = await ratelimit.check_message_rate_limit(r, session, config, now=start + 60 * 10)
        assert wait is not None and 3000 < wait <= 3001
        assert (
            await ratelimit.check_message_rate_limit(r, session, config, now=start + 3600) is None
        )
    finally:
        await r.aclose()


def test_session_budget_and_daily_cap_answer_429(
    browser: ContractClient, db: psycopg.Connection, enqueued: FakeEnqueuer
) -> None:
    db.execute(
        "INSERT INTO usage_ledger (session_id, kind, cost_usd)"
        " SELECT session_id, 'classify', 0.15 FROM sessions"
    )
    refused = browser.post(MESSAGES, json=_message())
    assert (refused.status_code, refused.json()["code"]) == (429, "at_capacity")

    db.execute("DELETE FROM usage_ledger")
    db.execute("INSERT INTO usage_ledger (kind, cost_usd) VALUES ('classify', 5.00)")
    refused = browser.post(MESSAGES, json=_message())
    assert (refused.status_code, refused.json()["code"]) == (429, "at_capacity")
    assert _count(db, "messages") == 0
    assert enqueued.queued == []


def test_enqueue_failure_keeps_the_message_queued(
    browser: ContractClient, db: psycopg.Connection
) -> None:
    app.state.enqueue_message = FakeEnqueuer(fail=True)
    response = browser.post(MESSAGES, json=_message())
    assert response.status_code == 202
    assert db.execute("SELECT status::text FROM messages").fetchone() == ("queued",)


def test_task_name_is_the_one_dv033_registers() -> None:
    assert PROCESS_MESSAGE_TASK == "dv.process_message"
