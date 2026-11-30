"""DV-072: rate limits, the per-address session limit, and drill C10 (ACCEPTANCE.md).

C10: "Clear cookies repeatedly. The per-IP new-session limit stops a fresh budget after 5 sessions
in an hour." Real Postgres and Redis; Hindsight is the in-memory fake.
"""

import asyncio
import json
import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest
import redis.asyncio as aioredis
from config_values import CONTRACT, ENV
from drift.contract_tools import ContractClient

from dv_api import ratelimit
from dv_api.config import Config, load_config
from dv_api.db.migrate import migrate
from dv_api.main import app
from dv_api.memory import BankConfig, InMemoryMemoryLayer
from dv_api.seed import load_moment, load_seed

REPO = Path(__file__).resolve().parents[1]
SEED = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
SESSION = "/delphisvision/api/v1/session"
MESSAGES = "/delphisvision/api/v1/messages"
CADDY = ("172.18.0.9", 40000)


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


class Browsers:
    """Fresh browsers (empty cookie jars) on the running app, all behind Caddy."""

    def __init__(self, server: ContractClient) -> None:
        self._server = server
        self.queued: list[uuid.UUID] = []

    def __call__(self, address: str) -> ContractClient:
        browser = ContractClient(
            app,
            base_url="https://app.test",
            headers={"X-Forwarded-For": address},
            client=CADDY,
        )
        browser.portal = self._server.portal
        return browser


@pytest.fixture
def browsers(db: psycopg.Connection, config_env: None) -> Iterator[Browsers]:
    with ContractClient(app) as server:
        memory = InMemoryMemoryLayer()
        memory.create_bank("dv-seed", BankConfig())
        app.state.memory = memory
        opened = Browsers(server)
        app.state.enqueue_message = opened.queued.append
        yield opened


def _message() -> dict:
    return {
        "source": "sim",
        "author_id": "visitor",
        "text": "Actually, let's push the launch back a month",
        "transaction_id": str(uuid.uuid4()),
        "origin": "external",
    }


def _sessions(db: psycopg.Connection) -> int:
    row = db.execute("SELECT count(*) FROM sessions").fetchone()
    assert row is not None
    return row[0]


# ---------------------------------------------------------------------------
# Drill C10
# ---------------------------------------------------------------------------


def test_c10_clearing_cookies_stops_a_fresh_budget_after_five_sessions(
    browsers: Browsers, db: psycopg.Connection, config: Config
) -> None:
    limit = config.sessions.new_sessions_per_ip_per_hour
    assert limit == 5
    address = "203.0.113.10"

    first = browsers(address)
    started = first.post(SESSION)
    assert started.status_code == 200
    assert first.post(MESSAGES, json=_message()).status_code == 202
    db.execute(  # this visitor used up the budget
        "INSERT INTO usage_ledger (session_id, kind, cost_usd)"
        " SELECT session_id, 'classify', 0.15 FROM sessions"
    )
    refused = first.post(MESSAGES, json=_message())
    assert (refused.status_code, refused.json()["code"]) == (429, "at_capacity")
    assert "retry-after" not in refused.headers  # a session budget never refills

    # Clearing cookies is a fresh browser: each gets a new session, sandbox and budget, until 5.
    for _ in range(limit - 1):
        fresh = browsers(address).post(SESSION)
        assert fresh.status_code == 200
        assert fresh.json()["usage"]["used_usd"] == 0
        assert fresh.json()["usage"]["state"] == "ok"
    assert _sessions(db) == limit

    for _ in range(3):  # and keeps clearing
        denied = browsers(address).post(SESSION)
        assert denied.status_code == 429
        body = denied.json()
        assert body["code"] == "session_limit"
        assert 3590 < body["retry_after_seconds"] <= 3600
        assert denied.headers["retry-after"] == str(body["retry_after_seconds"])
        assert "set-cookie" not in denied.headers
    assert _sessions(db) == limit  # no sixth budget was handed out

    # Returning with the old cookie still works (viewing keeps working at the cap)...
    assert first.post(SESSION).status_code == 200
    # ...another address is unaffected, and the hour passing opens a slot again.
    assert browsers("203.0.113.11").post(SESSION).status_code == 200
    db.execute("UPDATE sessions SET created_at = created_at - interval '61 minutes'")
    db.execute("UPDATE sandboxes SET state = 'deleted' WHERE kind = 'visitor'")  # free capacity
    assert browsers(address).post(SESSION).status_code == 200


def test_c10_a_spoofed_forwarded_for_does_not_reset_the_limit(browsers: Browsers) -> None:
    # Caddy appends the address it saw; anything the visitor wrote before it is ignored.
    statuses = [
        browsers(f"198.51.100.{n}, 203.0.113.20").post(SESSION).status_code for n in range(6)
    ]
    assert statuses == [200] * 5 + [429]


# ---------------------------------------------------------------------------
# Every 429 answers the same way
# ---------------------------------------------------------------------------


def test_message_rate_limit_sends_retry_after(browsers: Browsers, config: Config) -> None:
    browser = browsers("203.0.113.30")
    assert browser.post(SESSION).status_code == 200
    for _ in range(config.rate_limits.messages_per_session_per_minute):
        assert browser.post(MESSAGES, json=_message()).status_code == 202
    refused = browser.post(MESSAGES, json=_message())
    assert refused.status_code == 429
    assert refused.json()["code"] == "rate_limited"
    assert refused.headers["retry-after"] == str(refused.json()["retry_after_seconds"])


def test_daily_cap_says_when_it_resets(browsers: Browsers, db: psycopg.Connection) -> None:
    browser = browsers("203.0.113.31")
    assert browser.post(SESSION).status_code == 200
    db.execute("INSERT INTO usage_ledger (kind, cost_usd) VALUES ('classify', 5.00)")
    refused = browser.post(MESSAGES, json=_message())
    assert (refused.status_code, refused.json()["code"]) == (429, "at_capacity")
    wait = refused.json()["retry_after_seconds"]
    assert 0 < wait <= 86401
    assert refused.headers["retry-after"] == str(wait)


def test_seconds_until_next_utc_day() -> None:
    assert ratelimit.seconds_until_next_utc_day(datetime(2026, 12, 2, 23, 59, 0, tzinfo=UTC)) == 61
    assert ratelimit.seconds_until_next_utc_day(datetime(2026, 12, 2, 0, 0, 0, tzinfo=UTC)) == 86401


def test_review_actions_are_limited_per_session_per_minute(config: Config) -> None:
    url = os.environ.get("REDIS_URL")
    if not url:
        pytest.skip("REDIS_URL not set; run `make test` for Redis tests")
    asyncio.run(_reviews(aioredis.Redis.from_url(url), config))


async def _reviews(r: aioredis.Redis, config: Config) -> None:
    session, other = uuid.uuid4(), uuid.uuid4()
    start = 60 * 10_000_000 + 0.5
    limit = config.rate_limits.review_actions_per_session_per_minute
    try:
        for _ in range(limit):
            assert await ratelimit.check_review_rate_limit(r, session, config, now=start) is None
        wait = await ratelimit.check_review_rate_limit(r, session, config, now=start + 10)
        assert wait == 50
        # Per session, separate from messages, and the next minute starts fresh.
        assert await ratelimit.check_review_rate_limit(r, other, config, now=start) is None
        assert await ratelimit.check_message_rate_limit(r, session, config, now=start) is None
        assert await ratelimit.check_review_rate_limit(r, session, config, now=start + 60) is None
    finally:
        await r.aclose()
