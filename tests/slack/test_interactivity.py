"""``POST /v1/slack/interactivity`` (DV-050) against the signed ``block_actions`` fixtures.

Done when: a signed ``block_actions`` fixture applies a review; a double click is one action.
The real app runs against real Postgres and Redis. Celery enqueuers are fakes that record their
calls, and the prompt replacement runs DV-045's ``sync_prompt`` against an in-process fake Slack
Web API. Nothing calls Slack.
"""

import json
import os
import threading
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx2
import psycopg
import pytest
import redis
from config_values import CONTRACT, ENV
from drift.contract_tools import ContractClient

from dv_api import ghosts, slack, slack_interactivity
from dv_api.config import load_config
from dv_api.db.migrate import migrate
from dv_api.main import app
from dv_api.memory import InMemoryMemoryLayer
from dv_api.outbox import redis_client
from dv_api.sandboxes import copy_seed_rows
from dv_api.seed import load_moment, load_seed
from dv_api.slack_prompts import NO_LONGER_OPEN, sync_prompt
from slack.make_fixtures import (
    BLOCK_ACTIONS,
    CHANNEL,
    FIXTURES,
    HUMAN,
    TEAM,
    TEST_SIGNING_SECRET,
    TIMESTAMP,
)

REPO = Path(__file__).resolve().parents[2]
SEED = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
CONFIG = load_config(CONTRACT, ENV)
URL = "/delphisvision/api/v1/slack/interactivity"
GHOST = BLOCK_ACTIONS["actions"][0]["value"]  # gh_ab12cd34ef56
PROMPT_TS = BLOCK_ACTIONS["container"]["message_ts"]
OTHER_USER = "U0456DEF"  # the reviewer in block_actions_reject


def fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def signed(payload: dict[str, Any]) -> tuple[bytes, dict[str, str]]:
    body = urlencode({"payload": json.dumps(payload, separators=(",", ":"))}).encode()
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "X-Slack-Request-Timestamp": str(TIMESTAMP),
        "X-Slack-Signature": slack.sign(TEST_SIGNING_SECRET, str(TIMESTAMP), body),
    }
    return body, headers


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.lock = threading.Lock()

    def __call__(self, *args: Any) -> None:  # noqa: ANN401
        with self.lock:
            self.calls.append(args)


class FakeSlack:
    """A ``SlackApi`` that records calls and answers like Slack."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call(self, method: str, body: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((method, body))
        return {"ok": True, "channel": body["channel"], "ts": body.get("ts", PROMPT_TS)}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def db(db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[psycopg.Connection]:
    monkeypatch.setenv("DATABASE_URL", db_url)
    with psycopg.connect(db_url, autocommit=True) as c:
        migrate(c)
        load_seed(c, SEED, now=load_moment({"SEED_CLOCK": "2026-12-02"}))
        yield c


@pytest.fixture
def owner(db: psycopg.Connection) -> uuid.UUID:
    """The owner sandbox as ``make reset-live`` leaves it, seeded."""
    row = db.execute(
        "INSERT INTO sandboxes (kind, state, bank_id) VALUES ('slack', 'provisioning', %s)"
        " RETURNING sandbox_id",
        (slack.owner_bank_id(CONFIG),),
    ).fetchone()
    assert row is not None
    copy_seed_rows(db, CONFIG.seed.seed_bank_id, row[0], 60)
    db.execute("UPDATE sandboxes SET state = 'ready' WHERE sandbox_id = %s", (row[0],))
    return row[0]


@pytest.fixture
def ghost(db: psycopg.Connection, owner: uuid.UUID) -> str:
    """The pending revision of D-004 the fixture's buttons point at, with its prompt posted."""
    txn = uuid.uuid4()
    row = db.execute(
        "INSERT INTO messages (sandbox_id, source, author_id, channel_id, text, slack_ts, origin,"
        " transaction_id) VALUES (%s, 'slack', %s, %s, 'push the launch', '1796169599.000100',"
        " 'external', %s) RETURNING message_id",
        (owner, HUMAN, CHANNEL, txn),
    ).fetchone()
    assert row is not None
    with db.transaction():
        made = ghosts.create_ghost(
            db,
            owner,
            row[0],
            ghosts.Proposal("revision", "Launch moves to March 10", 0.78, "D-004"),
            ttl_seconds=600,
            transaction_id=txn,
            ghost_id=GHOST,
        )
    assert made == GHOST
    db.execute(
        "UPDATE ghosts SET slack_channel = %s, slack_prompt_ts = %s WHERE ghost_id = %s",
        (CHANNEL, PROMPT_TS, GHOST),
    )
    return GHOST


@pytest.fixture
def r() -> Iterator[redis.Redis]:
    if not os.environ.get("REDIS_URL"):
        pytest.skip("REDIS_URL not set")
    client = redis_client()
    client.flushdb()
    yield client
    client.flushdb()
    client.close()


@pytest.fixture
def client(config_env: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[ContractClient]:
    monkeypatch.setenv("SLACK_SIGNING_SECRET", TEST_SIGNING_SECRET)
    monkeypatch.setattr(slack, "clock", lambda: TIMESTAMP + 3)
    with ContractClient(app, base_url="https://app.test") as c:
        app.state.memory = InMemoryMemoryLayer()
        yield c


@pytest.fixture
def synced(client: ContractClient) -> Recorder:
    """``dv.slack_sync_prompt`` enqueues, as ghost IDs."""
    fake = Recorder()
    app.state.enqueue_prompt_sync = fake
    app.state.enqueue_retain = Recorder()
    return fake


def click(
    client: ContractClient, name: str = "block_actions", body: bytes | None = None, **hdrs: str
) -> httpx2.Response:
    f = fixture(name)
    return client.post(
        URL,
        content=body if body is not None else f["body"].encode(),
        headers={**f["headers"], **hdrs},
    )


def reviews(db: psycopg.Connection) -> list[tuple[Any, ...]]:
    return db.execute(
        "SELECT ghost_id, transaction_id, action::text, actor_id, origin::text, result::text"
        " FROM review_actions ORDER BY id"
    ).fetchall()


def status(db: psycopg.Connection) -> tuple[Any, ...]:
    row = db.execute(
        "SELECT status::text, resolved_by FROM ghosts WHERE ghost_id = %s", (GHOST,)
    ).fetchone()
    assert row is not None
    return tuple(row)


def d004_version(db: psycopg.Connection, owner: uuid.UUID) -> int:
    row = db.execute(
        "SELECT current_version FROM decisions WHERE sandbox_id = %s AND decision_id = 'D-004'",
        (owner,),
    ).fetchone()
    assert row is not None
    return int(row[0])


# ---------------------------------------------------------------------------
# Done when: a signed block_actions fixture applies a review
# ---------------------------------------------------------------------------


def test_signed_block_actions_fixture_applies_the_approval(
    client: ContractClient,
    db: psycopg.Connection,
    owner: uuid.UUID,
    ghost: str,
    synced: Recorder,
) -> None:
    before = d004_version(db, owner)
    response = click(client)
    assert response.status_code == 200
    assert response.content == b""
    assert status(db) == ("approved", HUMAN)
    assert d004_version(db, owner) == before + 1
    txn = uuid.uuid5(slack.DELPHI_NAMESPACE, f"{TEAM}:{PROMPT_TS}:ghost_approve:{HUMAN}")
    assert reviews(db) == [(GHOST, txn, "approve", HUMAN, "external", "applied")]
    assert synced.calls == [(GHOST,)]
    # A Slack review is not the sim visitor's own action.
    visitor = db.execute(
        "SELECT bool_or(caused_by_visitor) FROM event_log WHERE sandbox_id = %s"
        " AND transaction_id = %s",
        (owner, txn),
    ).fetchone()
    assert visitor == (False,)


def test_signed_reject_fixture_applies_the_rejection(
    client: ContractClient,
    db: psycopg.Connection,
    owner: uuid.UUID,
    ghost: str,
    synced: Recorder,
) -> None:
    before = d004_version(db, owner)
    assert click(client, "block_actions_reject").status_code == 200
    assert status(db) == ("rejected", OTHER_USER)
    assert d004_version(db, owner) == before
    [row] = reviews(db)
    assert row[2:] == ("reject", OTHER_USER, "external", "applied")
    assert synced.calls == [(GHOST,)]


# ---------------------------------------------------------------------------
# Done when: a double click is one action
# ---------------------------------------------------------------------------


def test_double_click_is_one_action(
    client: ContractClient,
    db: psycopg.Connection,
    owner: uuid.UUID,
    ghost: str,
    synced: Recorder,
) -> None:
    before = d004_version(db, owner)
    assert click(client).status_code == 200
    # The second click on the same button of the same prompt: a new action_ts, same transaction.
    second = json.loads(json.dumps(BLOCK_ACTIONS))
    second["actions"][0]["action_ts"] = "1796169602.000900"
    body, headers = signed(second)
    assert click(client, body=body, **headers).status_code == 200
    assert click(client).status_code == 200  # and Slack resending the first one
    assert d004_version(db, owner) == before + 1
    assert len(reviews(db)) == 1
    versions = db.execute(
        "SELECT count(*) FROM decision_versions WHERE sandbox_id = %s AND ghost_id = %s",
        (owner, GHOST),
    ).fetchone()
    assert versions == (1,)
    assert synced.calls == [(GHOST,)]


def test_simultaneous_double_click_is_one_action(
    config_env: None, db: psycopg.Connection, owner: uuid.UUID, ghost: str
) -> None:
    """Two clicks racing in two workers: the ``review_actions`` unique key makes one win."""
    review = slack_interactivity.to_review(BLOCK_ACTIONS, CONFIG)
    assert review is not None
    synced = Recorder()
    outcomes: list[Any] = []
    barrier = threading.Barrier(2)

    def run() -> None:
        barrier.wait()
        outcomes.append(
            slack_interactivity.apply_review(review, CONFIG, enqueue_prompt_sync=synced)
        )

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(o.duplicate for o in outcomes) == [False, True]
    assert {o.result for o in outcomes} == {"applied"}
    assert len(reviews(db)) == 1
    assert synced.calls == [(GHOST,)]


def test_approve_after_reject_is_refused_and_the_prompt_is_redrawn(
    client: ContractClient,
    db: psycopg.Connection,
    owner: uuid.UUID,
    ghost: str,
    synced: Recorder,
) -> None:
    before = d004_version(db, owner)
    assert click(client, "block_actions_reject").status_code == 200
    assert click(client).status_code == 200
    assert status(db) == ("rejected", OTHER_USER)
    assert d004_version(db, owner) == before
    assert [row[5] for row in reviews(db)] == ["applied", "conflict"]
    assert synced.calls == [(GHOST,), (GHOST,)]


# ---------------------------------------------------------------------------
# Prompt replacement (DV-045's sync_prompt, run for each queued ghost)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("block_actions", f":white_check_mark: Approved by <@{HUMAN}>. "),
        ("block_actions_reject", f":x: Rejected by <@{OTHER_USER}>."),
    ],
)
def test_the_prompt_is_replaced_without_buttons(
    client: ContractClient,
    db: psycopg.Connection,
    owner: uuid.UUID,
    ghost: str,
    synced: Recorder,
    r: redis.Redis,
    name: str,
    expected: str,
) -> None:
    assert click(client, name).status_code == 200
    fake = FakeSlack()
    for (ghost_id,) in synced.calls:
        assert sync_prompt(db, r, fake, CONFIG, ghost_id) == "updated"
    [(method, body)] = fake.calls
    assert method == "chat.update"
    assert (body["channel"], body["ts"]) == (CHANNEL, PROMPT_TS)
    assert body["text"].startswith(expected)
    if name == "block_actions":
        assert body["text"].endswith(f"is now v{d004_version(db, owner)}.")
    assert not [b for b in body["blocks"] if b["type"] == "actions"]
    assert body["metadata"]["event_type"] == "delphi_message"


def test_a_closed_ghost_gets_the_no_longer_open_text(
    client: ContractClient,
    db: psycopg.Connection,
    owner: uuid.UUID,
    ghost: str,
    synced: Recorder,
    r: redis.Redis,
) -> None:
    db.execute(
        "UPDATE ghosts SET expires_at = now() - interval '1 second' WHERE ghost_id = %s", (GHOST,)
    )
    assert click(client).status_code == 200
    assert status(db)[0] == "expired"
    fake = FakeSlack()
    sync_prompt(db, r, fake, CONFIG, synced.calls[0][0])
    assert fake.calls[0][1]["text"] == NO_LONGER_OPEN


# ---------------------------------------------------------------------------
# Signature and ignored callbacks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {
            "body": fixture("block_actions")["body"]
            .replace("ghost_approve", "ghost_reject")
            .encode()
        },
        {"X-Slack-Signature": "v0=" + "0" * 64},
        {"X-Slack-Request-Timestamp": str(TIMESTAMP - 600)},
    ],
    ids=["tampered", "bad-signature", "stale"],
)
def test_bad_signatures_are_refused(
    client: ContractClient,
    db: psycopg.Connection,
    owner: uuid.UUID,
    ghost: str,
    synced: Recorder,
    change: dict[str, Any],
) -> None:
    assert click(client, **change).status_code == 401
    assert reviews(db) == []
    assert status(db) == ("pending", None)


def test_no_signing_secret_is_refused(
    client: ContractClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SLACK_SIGNING_SECRET")
    assert click(client).status_code == 401


def _variant(**changes: Any) -> dict[str, Any]:  # noqa: ANN401
    payload = json.loads(json.dumps(BLOCK_ACTIONS))
    for path, value in changes.items():
        target = payload
        *parents, last = path.split("__")
        for key in parents:
            target = target[int(key)] if isinstance(target, list) else target[key]
        target[last] = value
    return payload


@pytest.mark.parametrize(
    "payload",
    [
        _variant(type="view_submission"),
        _variant(actions__0__action_id="something_else"),
        _variant(actions=[]),
        _variant(channel={"id": "C0OTHER"}),
        _variant(actions__0__value="gh_doesnotexist"),
        _variant(container={"type": "message"}),
    ],
    ids=[
        "not-block-actions",
        "other-action",
        "no-actions",
        "other-channel",
        "unknown-ghost",
        "no-ts",
    ],
)
def test_other_callbacks_are_acknowledged_and_ignored(
    client: ContractClient,
    db: psycopg.Connection,
    owner: uuid.UUID,
    ghost: str,
    synced: Recorder,
    payload: dict[str, Any],
) -> None:
    body, headers = signed(payload)
    assert click(client, body=body, **headers).status_code == 200
    assert reviews(db) == []
    assert status(db) == ("pending", None)
    assert synced.calls == []


def test_not_a_form_is_acknowledged(client: ContractClient) -> None:
    body = b"not a form"
    sig = slack.sign(TEST_SIGNING_SECRET, str(TIMESTAMP), body)
    assert click(client, body=body, **{"X-Slack-Signature": sig}).status_code == 200


def test_without_the_owner_sandbox_the_click_is_acknowledged_and_dropped(
    client: ContractClient, db: psycopg.Connection, synced: Recorder
) -> None:
    assert click(client).status_code == 200
    assert reviews(db) == []
    assert synced.calls == []


def test_a_click_in_a_visitor_sandbox_ghost_is_never_applied(
    client: ContractClient,
    db: psycopg.Connection,
    owner: uuid.UUID,
    ghost: str,
    synced: Recorder,
) -> None:
    """Slack reviews only ever reach the owner sandbox."""
    db.execute("UPDATE sandboxes SET state = 'expiring' WHERE sandbox_id = %s", (owner,))
    assert click(client).status_code == 200
    assert reviews(db) == []


def test_transaction_id_is_per_prompt_button_and_user() -> None:
    base = slack_interactivity.review_transaction_id("T1", "1.0", "ghost_approve", "U1")
    assert base == slack_interactivity.review_transaction_id("T1", "1.0", "ghost_approve", "U1")
    assert base != slack_interactivity.review_transaction_id("T1", "1.0", "ghost_reject", "U1")
    assert base != slack_interactivity.review_transaction_id("T1", "1.0", "ghost_approve", "U2")
    assert base != slack_interactivity.review_transaction_id("T1", "2.0", "ghost_approve", "U1")
