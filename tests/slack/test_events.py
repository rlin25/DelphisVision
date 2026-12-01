"""``POST /v1/slack/events`` (DV-044) against the signed fixtures in ``tests/slack/fixtures/``.

slack-contract.md, Local testing: a signed ``url_verification``, a plain message event, a
bot-authored event, a redelivered event and a signed ``block_actions`` payload, plus signature
tests (valid, wrong secret, stale timestamp, tampered body). The real app runs against real
Postgres; the enqueuer is a fake that records message IDs, as in ``tests/test_messages.py``.
"""

import json
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2
import psycopg
import pytest
from config_values import CONTRACT, ENV
from drift.contract_tools import ContractClient

from dv_api import slack
from dv_api.config import Config, load_config
from dv_api.db.migrate import migrate
from dv_api.main import app
from dv_api.memory import InMemoryMemoryLayer
from dv_api.seed import load_moment, load_seed
from slack.make_fixtures import (
    CASES,
    FIXTURES,
    TEAM,
    TEST_SIGNING_SECRET,
    TIMESTAMP,
    build,
)

REPO = Path(__file__).resolve().parents[2]
SEED = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
EVENTS = "/delphisvision/api/v1/slack/events"
IGNORED = [
    "message_bot",
    "message_self",
    "message_self_user_only",
    "message_metadata_only",
    "message_edited",
    "message_other_channel",
]


def fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


class FakeEnqueuer:
    def __init__(self) -> None:
        self.queued: list[uuid.UUID] = []

    def __call__(self, message_id: uuid.UUID) -> None:
        self.queued.append(message_id)


@pytest.fixture
def config() -> Config:
    return load_config(CONTRACT, ENV)


@pytest.fixture
def at_fixture_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Slack's clock as it was when the fixtures were signed (a few seconds later)."""
    monkeypatch.setattr(slack, "clock", lambda: TIMESTAMP + 3)


@pytest.fixture
def client(
    config_env: None, at_fixture_time: None, monkeypatch: pytest.MonkeyPatch
) -> Iterator[ContractClient]:
    monkeypatch.setenv("SLACK_SIGNING_SECRET", TEST_SIGNING_SECRET)
    with ContractClient(app, base_url="https://app.test") as c:
        app.state.memory = InMemoryMemoryLayer()
        yield c


@pytest.fixture
def db(db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[psycopg.Connection]:
    monkeypatch.setenv("DATABASE_URL", db_url)
    with psycopg.connect(db_url, autocommit=True) as c:
        migrate(c)
        load_seed(c, SEED, now=load_moment({"SEED_CLOCK": "2026-12-02"}))
        yield c


@pytest.fixture
def owner_sandbox(db: psycopg.Connection, config: Config) -> uuid.UUID:
    """The fixed Slack sandbox, as ``make reset-live`` (DV-083) leaves it."""
    row = db.execute(
        "INSERT INTO sandboxes (kind, state, bank_id) VALUES ('slack', 'ready', %s)"
        " RETURNING sandbox_id",
        (slack.owner_bank_id(config),),
    ).fetchone()
    assert row is not None
    return row[0]


@pytest.fixture
def enqueued(client: ContractClient) -> FakeEnqueuer:
    fake = FakeEnqueuer()
    app.state.enqueue_message = fake
    return fake


def deliver(
    client: ContractClient,
    name: str,
    body: str | None = None,
    headers: dict[str, str] | None = None,
) -> httpx2.Response:
    f = fixture(name)
    sent = {**f["headers"], **(headers or {})}
    return client.post(EVENTS, content=(body or f["body"]).encode(), headers=sent)


def rows(db: psycopg.Connection) -> list[tuple[Any, ...]]:
    return db.execute(
        "SELECT sandbox_id, source::text, origin::text, author_id, channel_id, text, slack_ts,"
        " transaction_id, status::text, message_id FROM messages ORDER BY created_at"
    ).fetchall()


# ---------------------------------------------------------------------------
# The fixtures themselves
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", list(CASES))
def test_fixture_is_current_and_signed_with_the_test_secret(name: str) -> None:
    f = fixture(name)
    assert f == build(name), "run python tests/slack/make_fixtures.py"
    assert slack.verify_signature(
        TEST_SIGNING_SECRET,
        {k.lower(): v for k, v in f["headers"].items()},
        f["body"].encode(),
        300,
        now=TIMESTAMP,
    )


# ---------------------------------------------------------------------------
# Signature verification
# ---------------------------------------------------------------------------


def _headers(name: str) -> dict[str, str]:
    return {k.lower(): v for k, v in fixture(name)["headers"].items()}


def test_signature_valid() -> None:
    body = fixture("message_plain")["body"].encode()
    assert slack.verify_signature(
        TEST_SIGNING_SECRET, _headers("message_plain"), body, 300, TIMESTAMP
    )


def test_signature_wrong_secret() -> None:
    body = fixture("message_plain")["body"].encode()
    assert not slack.verify_signature(
        "another-secret", _headers("message_plain"), body, 300, TIMESTAMP
    )


@pytest.mark.parametrize("skew", [301, -301, 3600])
def test_signature_stale_timestamp(skew: int) -> None:
    body = fixture("message_plain")["body"].encode()
    headers = _headers("message_plain")
    assert not slack.verify_signature(TEST_SIGNING_SECRET, headers, body, 300, TIMESTAMP + skew)


def test_signature_tampered_body() -> None:
    body = fixture("message_plain")["body"].replace("a month", "a year").encode()
    assert not slack.verify_signature(
        TEST_SIGNING_SECRET, _headers("message_plain"), body, 300, TIMESTAMP
    )


@pytest.mark.parametrize("missing", ["x-slack-request-timestamp", "x-slack-signature"])
def test_signature_missing_header(missing: str) -> None:
    body = fixture("message_plain")["body"].encode()
    headers = {k: v for k, v in _headers("message_plain").items() if k != missing}
    assert not slack.verify_signature(TEST_SIGNING_SECRET, headers, body, 300, TIMESTAMP)


def test_signature_needs_a_secret() -> None:
    body = fixture("message_plain")["body"].encode()
    assert not slack.verify_signature(None, _headers("message_plain"), body, 300, TIMESTAMP)


@pytest.mark.parametrize(
    "change",
    [
        {"body": fixture("message_plain")["body"].replace("a month", "a year")},
        {"headers": {"X-Slack-Signature": "v0=" + "0" * 64}},
        {"headers": {"X-Slack-Request-Timestamp": str(TIMESTAMP - 600)}},
    ],
    ids=["tampered", "bad-signature", "stale"],
)
def test_endpoint_rejects_bad_signatures(
    client: ContractClient, enqueued: FakeEnqueuer, change: dict[str, Any]
) -> None:
    assert deliver(client, "message_plain", **change).status_code == 401
    assert enqueued.queued == []


def test_endpoint_rejects_when_the_secret_is_wrong(
    client: ContractClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "not-the-secret-the-fixture-was-signed-with")
    assert deliver(client, "url_verification").status_code == 401


def test_endpoint_rejects_when_no_secret_is_configured(
    client: ContractClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SLACK_SIGNING_SECRET")
    assert deliver(client, "url_verification").status_code == 401


def test_endpoint_rejects_at_real_time(
    client: ContractClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replaying a recorded request later than the tolerance is refused."""
    monkeypatch.setattr(slack, "clock", time.time)
    assert deliver(client, "url_verification").status_code == 401


# ---------------------------------------------------------------------------
# url_verification and ingest
# ---------------------------------------------------------------------------


def test_url_verification_answers_the_challenge(client: ContractClient) -> None:
    response = deliver(client, "url_verification")
    assert response.status_code == 200
    challenge = json.loads(fixture("url_verification")["body"])["challenge"]
    assert response.json() == {"challenge": challenge}


def test_plain_message_is_ingested_into_the_owner_sandbox(
    client: ContractClient,
    db: psycopg.Connection,
    owner_sandbox: uuid.UUID,
    enqueued: FakeEnqueuer,
) -> None:
    response = deliver(client, "message_plain")
    assert response.status_code == 200
    assert response.content == b""
    [row] = rows(db)
    event = json.loads(fixture("message_plain")["body"])["event"]
    assert row[:9] == (
        owner_sandbox,
        "slack",
        "external",
        event["user"],
        event["channel"],
        event["text"],
        event["ts"],
        uuid.uuid5(slack.DELPHI_NAMESPACE, f"{TEAM}:Ev0PLAIN0001"),
        "queued",
    )
    assert enqueued.queued == [row[9]]


def test_redelivered_event_is_stored_and_queued_once(
    client: ContractClient,
    db: psycopg.Connection,
    owner_sandbox: uuid.UUID,
    enqueued: FakeEnqueuer,
) -> None:
    assert deliver(client, "message_plain").status_code == 200
    assert deliver(client, "message_redelivered").status_code == 200
    assert deliver(client, "message_redelivered").status_code == 200
    assert len(rows(db)) == 1
    assert len(enqueued.queued) == 1


def test_same_ts_under_another_event_id_is_one_message(
    client: ContractClient,
    db: psycopg.Connection,
    owner_sandbox: uuid.UUID,
    enqueued: FakeEnqueuer,
    at_fixture_time: None,
) -> None:
    """The ``(sandbox_id, slack_ts)`` index catches a resend Slack gave a new event_id."""
    assert deliver(client, "message_plain").status_code == 200
    body = fixture("message_plain")["body"].replace("Ev0PLAIN0001", "Ev0PLAIN0002")
    headers = {"X-Slack-Signature": slack.sign(TEST_SIGNING_SECRET, str(TIMESTAMP), body.encode())}
    assert deliver(client, "message_plain", body=body, headers=headers).status_code == 200
    assert len(rows(db)) == 1
    assert len(enqueued.queued) == 1


@pytest.mark.parametrize("name", IGNORED)
def test_ignored_events_are_acknowledged_and_not_stored(
    client: ContractClient,
    db: psycopg.Connection,
    owner_sandbox: uuid.UUID,
    enqueued: FakeEnqueuer,
    name: str,
) -> None:
    response = deliver(client, name)
    assert response.status_code == 200
    assert rows(db) == []
    assert enqueued.queued == []


def test_without_the_owner_sandbox_the_event_is_acknowledged_and_dropped(
    client: ContractClient, db: psycopg.Connection, enqueued: FakeEnqueuer
) -> None:
    assert deliver(client, "message_plain").status_code == 200
    assert rows(db) == []
    assert enqueued.queued == []


def test_at_the_global_daily_cap_the_event_is_acknowledged_and_dropped(
    client: ContractClient,
    db: psycopg.Connection,
    owner_sandbox: uuid.UUID,
    enqueued: FakeEnqueuer,
    config: Config,
) -> None:
    """Drill C7 for Slack: the daily cap refuses new messages from every sender (DV-071)."""
    db.execute(
        "INSERT INTO usage_ledger (kind, cost_usd) VALUES ('classify', %s)",
        (config.budget.global_daily_usd,),
    )
    assert deliver(client, "message_plain").status_code == 200
    assert rows(db) == []
    assert enqueued.queued == []


def test_visitor_sandboxes_are_never_fed(
    client: ContractClient,
    db: psycopg.Connection,
    owner_sandbox: uuid.UUID,
    enqueued: FakeEnqueuer,
) -> None:
    deliver(client, "message_plain")
    seed = db.execute("SELECT sandbox_id FROM sandboxes WHERE kind = 'seed'").fetchone()
    assert seed is not None
    count = db.execute(
        "SELECT count(*) FROM messages WHERE sandbox_id <> %s", (owner_sandbox,)
    ).fetchone()
    assert count == (0,)


def test_acknowledges_within_slacks_budget_even_when_storage_fails(
    client: ContractClient, enqueued: FakeEnqueuer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Storage runs after the response and never turns into an error Slack would retry."""
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none?connect_timeout=1")
    started = time.monotonic()
    response = deliver(client, "message_plain")
    assert response.status_code == 200
    assert time.monotonic() - started < 3
    assert enqueued.queued == []


def test_not_json_is_acknowledged(client: ContractClient) -> None:
    body = "not json"
    headers = {"X-Slack-Signature": slack.sign(TEST_SIGNING_SECRET, str(TIMESTAMP), body.encode())}
    assert deliver(client, "message_plain", body=body, headers=headers).status_code == 200


def test_transaction_id_is_deterministic() -> None:
    assert slack.transaction_id("T1", "Ev1") == slack.transaction_id("T1", "Ev1")
    assert slack.transaction_id("T1", "Ev1") != slack.transaction_id("T1", "Ev2")
    assert slack.DELPHI_NAMESPACE == uuid.UUID(
        "63ae6ea7-a659-5beb-a694-6324e8da72b1"
    )  # never changes
