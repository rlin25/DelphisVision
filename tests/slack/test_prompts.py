"""Slack review prompts (DV-045) against a fake Slack Web API on localhost. Never calls Slack.

Done when: the prompt appears with buttons and carries origin metadata. The fake server records
every ``chat.postMessage`` / ``chat.update`` the real :class:`SlackWebClient` sends over HTTP;
the posted message, echoed back as Slack would, is dropped by the DV-044 ingest filter.
"""

import json
import os
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
import redis
from config_values import CONTRACT, ENV

from dv_api import ghosts, slack, slack_prompts
from dv_api.classifier import RecordedModelClient
from dv_api.config import load_config
from dv_api.db.migrate import migrate
from dv_api.memory import InMemoryMemoryLayer
from dv_api.outbox import redis_client
from dv_api.sandboxes import copy_seed_rows
from dv_api.seed import load_moment, load_seed
from dv_api.slack_prompts import SlackApiError, SlackWebClient, sync_owner_sandbox, sync_prompt
from dv_api.worker import app as worker_app
from dv_api.worker.process import WorkerDeps, process_message
from slack.make_fixtures import BOT_ID, BOT_USER, CHANNEL, HUMAN, TEAM

REPO = Path(__file__).resolve().parents[2]
SEED = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
CONFIG = load_config(CONTRACT, ENV)
TOKEN = "xoxb-test-token-not-real"
REVIEWER = "U0REVIEWER"
G01 = REPO / "tests" / "fixtures" / "worker" / "g01_revision.json"


# ---------------------------------------------------------------------------
# Fake Slack Web API
# ---------------------------------------------------------------------------


class FakeSlack:
    """Records requests; ``script`` holds (status, headers, body) answers to give before ok."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.script: list[tuple[int, dict[str, str], dict[str, Any]]] = []
        self.next_ts = 1796169600

    def answer(self, method: str, body: dict[str, Any]) -> tuple[int, dict[str, str], Any]:
        if self.script:
            return self.script.pop(0)
        if method == "chat.postMessage":
            self.next_ts += 1
            return 200, {}, {"ok": True, "channel": body["channel"], "ts": f"{self.next_ts}.000100"}
        return 200, {}, {"ok": True, "channel": body["channel"], "ts": body["ts"]}

    def of(self, method: str) -> list[dict[str, Any]]:
        return [c["body"] for c in self.calls if c["method"] == method]


@pytest.fixture
def fake() -> Iterator[tuple[FakeSlack, str]]:
    state = FakeSlack()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            method = self.path.rsplit("/", 1)[-1]
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state.calls.append(
                {"method": method, "auth": self.headers["Authorization"], "body": body}
            )
            status, headers, answer = state.answer(method, body)
            data = json.dumps(answer).encode()
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: Any) -> None:  # noqa: ANN401
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state, f"http://127.0.0.1:{server.server_address[1]}/api"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def api(fake: tuple[FakeSlack, str]) -> SlackWebClient:
    return SlackWebClient(TOKEN, base_url=fake[1], timeout=2, sleep=lambda s: None)


@pytest.fixture
def calls(fake: tuple[FakeSlack, str]) -> FakeSlack:
    return fake[0]


# ---------------------------------------------------------------------------
# Database: the seed and the owner sandbox, as make reset-live leaves it
# ---------------------------------------------------------------------------


@pytest.fixture
def db(db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[psycopg.Connection]:
    monkeypatch.setenv("DATABASE_URL", db_url)
    with psycopg.connect(db_url, autocommit=True) as c:
        migrate(c)
        load_seed(c, SEED, now=load_moment({"SEED_CLOCK": "2026-12-02"}))
        yield c


@pytest.fixture
def owner(db: psycopg.Connection) -> UUID:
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
def r() -> Iterator[redis.Redis]:
    if not os.environ.get("REDIS_URL"):
        pytest.skip("REDIS_URL not set")
    client = redis_client()
    client.flushdb()
    yield client
    client.flushdb()
    client.close()


def slack_message(db: psycopg.Connection, sandbox: UUID, author: str = HUMAN) -> tuple[UUID, UUID]:
    txn = uuid4()
    row = db.execute(
        "INSERT INTO messages (sandbox_id, source, author_id, channel_id, text, slack_ts, origin,"
        " transaction_id) VALUES (%s, 'slack', %s, %s, 'push the launch', %s, 'external', %s)"
        " RETURNING message_id",
        (sandbox, author, CHANNEL, f"{uuid4().int % 10**10}.000200", txn),
    ).fetchone()
    assert row is not None
    return row[0], txn


def revision(
    db: psycopg.Connection,
    sandbox: UUID,
    author: str = HUMAN,
    text: str = "Launch moves to March 10",
) -> tuple[str, UUID]:
    message_id, txn = slack_message(db, sandbox, author)
    with db.transaction():
        ghost_id = ghosts.create_ghost(
            db,
            sandbox,
            message_id,
            ghosts.Proposal("revision", text, 0.78, target_decision_id="D-004"),
            ttl_seconds=600,
            transaction_id=txn,
        )
    assert ghost_id is not None
    return ghost_id, txn


def resolve(db: psycopg.Connection, ghost_id: str, status: str, by: str = REVIEWER) -> None:
    db.execute(
        "UPDATE ghosts SET status = %s, resolved_at = now(), resolved_by = %s WHERE ghost_id = %s",
        (status, by, ghost_id),
    )


def blocks_of(message: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [b for b in message["blocks"] if b["type"] == kind]


# ---------------------------------------------------------------------------
# Done when: prompt appears with buttons; carries origin metadata
# ---------------------------------------------------------------------------


def test_prompt_is_posted_with_buttons_and_origin_metadata(
    db: psycopg.Connection, owner: UUID, r: redis.Redis, api: SlackWebClient, calls: FakeSlack
) -> None:
    ghost_id, txn = revision(db, owner)
    assert sync_prompt(db, r, api, CONFIG, ghost_id) == "posted"

    [call] = calls.calls
    assert call["method"] == "chat.postMessage" and call["auth"] == f"Bearer {TOKEN}"
    body = call["body"]
    assert body["channel"] == CONFIG.slack.channel_id == CHANNEL
    assert body["text"] == "Review: proposed change: Public launch date"
    assert body["metadata"] == {
        "event_type": "delphi_message",
        "event_payload": {"origin": "system", "transaction_id": str(txn)},
    }
    [header] = blocks_of(body, "header")
    assert header["text"]["text"] == "Proposed change: Public launch date"
    [now_vs_proposed] = [b for b in blocks_of(body, "section") if "*Now" in b["text"]["text"]]
    assert now_vs_proposed["text"]["text"].startswith("*Now (v3):* ")
    assert now_vs_proposed["text"]["text"].endswith("*Proposed (v4):* Launch moves to March 10")
    context = blocks_of(body, "context")[0]["elements"][0]["text"]
    assert context == f"Confidence 0.78  •  expires in 10 min  •  from <@{HUMAN}>"
    [actions] = blocks_of(body, "actions")
    assert actions["block_id"] == f"ghost_{ghost_id}"
    assert [(b["action_id"], b["style"], b["value"]) for b in actions["elements"]] == [
        ("ghost_approve", "primary", ghost_id),
        ("ghost_reject", "danger", ghost_id),
    ]
    # the channel and ts are stored on the ghost so the prompt can be found again
    assert db.execute(
        "SELECT slack_channel, slack_prompt_ts FROM ghosts WHERE ghost_id = %s", (ghost_id,)
    ).fetchone() == (CHANNEL, "1796169601.000100")


def test_our_own_prompt_is_dropped_on_ingest(
    db: psycopg.Connection, owner: UUID, r: redis.Redis, api: SlackWebClient, calls: FakeSlack
) -> None:
    """Loop prevention: the prompt as Slack echoes it back never becomes a message."""
    ghost_id, _ = revision(db, owner)
    sync_prompt(db, r, api, CONFIG, ghost_id)
    posted = calls.of("chat.postMessage")[0]
    echoed = {"type": "message", "channel": CHANNEL, "text": posted["text"], "ts": "1.2"}
    echoed["metadata"] = posted["metadata"]
    payload = {"team_id": TEAM, "event_id": "Ev1", "authorizations": []}
    # by metadata alone, by bot id alone, and as Slack really sends it
    for event in (
        {**echoed, "user": HUMAN},
        {**{k: v for k, v in echoed.items() if k != "metadata"}, "bot_id": BOT_ID},
        {**echoed, "bot_id": BOT_ID, "user": BOT_USER},
    ):
        assert slack.to_message({**payload, "event": event}, CONFIG) is None


def test_sync_is_idempotent_and_adds_the_adversary_by_update(
    db: psycopg.Connection, owner: UUID, r: redis.Redis, api: SlackWebClient, calls: FakeSlack
) -> None:
    ghost_id, _ = revision(db, owner)
    assert sync_prompt(db, r, api, CONFIG, ghost_id) == "posted"
    assert sync_prompt(db, r, api, CONFIG, ghost_id) == "unchanged"
    assert sync_owner_sandbox(db, r, api, CONFIG) == {ghost_id: "unchanged"}
    assert len(calls.calls) == 1

    db.execute(
        "UPDATE ghosts SET adversary_challenge = 'This conflicts with the <SSO> scope cut.'"
        " WHERE ghost_id = %s",
        (ghost_id,),
    )
    assert sync_owner_sandbox(db, r, api, CONFIG) == {ghost_id: "updated"}
    [update] = calls.of("chat.update")
    assert update["ts"] == "1796169601.000100" and update["channel"] == CHANNEL
    texts = [b["text"]["text"] for b in blocks_of(update, "section")]
    assert ":warning: *Adversary:* This conflicts with the &lt;SSO&gt; scope cut." in texts
    assert blocks_of(update, "actions") and update["metadata"]["event_type"] == "delphi_message"


def test_hindsight_match_line(
    db: psycopg.Connection, owner: UUID, r: redis.Redis, api: SlackWebClient, calls: FakeSlack
) -> None:
    ghost_id, _ = revision(db, owner)
    db.execute(
        "UPDATE ghosts SET candidate_source = 'recall', candidate_matches = %s WHERE ghost_id = %s",
        (
            json.dumps(
                [
                    {"decision_id": "D-004", "rank": 1, "current_version": 3},
                    {"decision_id": "D-008", "rank": 2, "current_version": 1},
                ]
            ),
            ghost_id,
        ),
    )
    sync_prompt(db, r, api, CONFIG, ghost_id)
    contexts = [
        b["elements"][0]["text"] for b in blocks_of(calls.of("chat.postMessage")[0], "context")
    ]
    assert "Hindsight match: D-004 (rank 1 of 2)" in contexts


def test_competing_prompts_name_each_other(
    db: psycopg.Connection, owner: UUID, r: redis.Redis, api: SlackWebClient, calls: FakeSlack
) -> None:
    first, _ = revision(db, owner, HUMAN)
    second, _ = revision(db, owner, "U0SECOND", "Launch moves to April 1")
    results = sync_owner_sandbox(db, r, api, CONFIG)
    assert results == {first: "posted", second: "posted"}
    posts = calls.of("chat.postMessage")

    def competing(message: dict[str, Any]) -> list[str]:
        return [
            b["text"]["text"]
            for b in blocks_of(message, "section")
            if "Competing" in b["text"]["text"]
        ]

    assert competing(posts[0]) == [
        ":twisted_rightwards_arrows: Competing with a proposal from <@U0SECOND>"
    ]
    assert competing(posts[1]) == [
        f":twisted_rightwards_arrows: Competing with a proposal from <@{HUMAN}>"
    ]


# ---------------------------------------------------------------------------
# chat.update after approve / reject / expire
# ---------------------------------------------------------------------------


def test_approval_replaces_the_prompt(
    db: psycopg.Connection, owner: UUID, r: redis.Redis, api: SlackWebClient, calls: FakeSlack
) -> None:
    ghost_id, _ = revision(db, owner)
    sync_prompt(db, r, api, CONFIG, ghost_id)
    review_txn = uuid4()
    with db.transaction():
        db.execute(
            "INSERT INTO review_actions (sandbox_id, ghost_id, transaction_id, action, actor_id,"
            " origin, result) VALUES (%s, %s, %s, 'approve', %s, 'external', 'applied')",
            (owner, ghost_id, review_txn, REVIEWER),
        )
        db.execute(
            "UPDATE decisions SET current_version = 4"
            " WHERE sandbox_id = %s AND decision_id = 'D-004'",
            (owner,),
        )
        db.execute(
            "INSERT INTO decision_versions (sandbox_id, decision_id, version, kind, text, ghost_id)"
            " VALUES (%s, 'D-004', 4, 'revised', 'Launch moves to March 10', %s)",
            (owner, ghost_id),
        )
        resolve(db, ghost_id, "approved")
    assert sync_owner_sandbox(db, r, api, CONFIG) == {ghost_id: "updated"}
    [update] = calls.of("chat.update")
    assert update["text"] == (
        f":white_check_mark: Approved by <@{REVIEWER}>. Public launch date is now v4."
    )
    assert not blocks_of(update, "actions")  # the buttons are gone
    assert update["metadata"]["event_payload"] == {
        "origin": "system",
        "transaction_id": str(review_txn),
    }
    assert sync_owner_sandbox(db, r, api, CONFIG) == {ghost_id: "unchanged"}


@pytest.mark.parametrize(
    ("status", "text"),
    [
        ("rejected", f":x: Rejected by <@{REVIEWER}>."),
        ("expired", slack_prompts.NO_LONGER_OPEN),
        ("target_moved", slack_prompts.NO_LONGER_OPEN),
        ("lost_to_competing", slack_prompts.NO_LONGER_OPEN),
    ],
)
def test_other_outcomes_replace_the_prompt(
    db: psycopg.Connection,
    owner: UUID,
    r: redis.Redis,
    api: SlackWebClient,
    calls: FakeSlack,
    status: str,
    text: str,
) -> None:
    ghost_id, _ = revision(db, owner)
    sync_prompt(db, r, api, CONFIG, ghost_id)
    resolve(db, ghost_id, status, REVIEWER if status == "rejected" else "system")
    sync_prompt(db, r, api, CONFIG, ghost_id)
    [update] = calls.of("chat.update")
    assert update["text"] == text and not blocks_of(update, "actions")


def test_resolved_ghost_without_prompt_is_not_posted(
    db: psycopg.Connection, owner: UUID, r: redis.Redis, api: SlackWebClient, calls: FakeSlack
) -> None:
    ghost_id, _ = revision(db, owner)
    resolve(db, ghost_id, "expired", "system")
    assert sync_prompt(db, r, api, CONFIG, ghost_id) == "skipped"
    assert sync_owner_sandbox(db, r, api, CONFIG) == {}
    assert calls.calls == []


def test_visitor_sandbox_ghosts_never_reach_slack(
    db: psycopg.Connection, owner: UUID, r: redis.Redis, api: SlackWebClient, calls: FakeSlack
) -> None:
    seed = db.execute("SELECT sandbox_id FROM sandboxes WHERE kind = 'seed'").fetchone()
    assert seed is not None
    ghost_id, _ = revision(db, seed[0])
    assert sync_prompt(db, r, api, CONFIG, ghost_id) == "skipped"
    assert calls.calls == []


# ---------------------------------------------------------------------------
# Error handling: timeout and one retry, Retry-After once, failure flagged
# ---------------------------------------------------------------------------


def test_429_honors_retry_after_once(calls: FakeSlack, fake: tuple[FakeSlack, str]) -> None:
    slept: list[float] = []
    api = SlackWebClient(TOKEN, base_url=fake[1], timeout=2, sleep=slept.append)
    calls.script = [(429, {"Retry-After": "3"}, {"ok": False, "error": "ratelimited"})]
    assert api.call("chat.update", {"channel": CHANNEL, "ts": "1.1"})["ok"]
    assert slept == [3.0] and len(calls.calls) == 2

    calls.script = [(429, {"Retry-After": "1"}, {"ok": False})] * 2
    with pytest.raises(SlackApiError, match="HTTP 429"):
        api.call("chat.update", {"channel": CHANNEL, "ts": "1.1"})


def test_server_error_is_retried_once(api: SlackWebClient, calls: FakeSlack) -> None:
    calls.script = [(500, {}, {"ok": False})]
    assert api.call("chat.update", {"channel": CHANNEL, "ts": "1.1"})["ok"]
    calls.script = [(502, {}, {"ok": False})] * 2
    with pytest.raises(SlackApiError, match="HTTP 502"):
        api.call("chat.update", {"channel": CHANNEL, "ts": "1.1"})
    calls.script = [(200, {}, {"ok": False, "error": "channel_not_found"})]
    with pytest.raises(SlackApiError, match="channel_not_found"):
        api.call("chat.postMessage", {"channel": CHANNEL})


def test_unreachable_slack_is_retried_once_then_fails() -> None:
    attempts: list[int] = []
    api = SlackWebClient(TOKEN, base_url="http://127.0.0.1:9/api", timeout=1)
    original = slack_prompts.urllib.request.urlopen

    def counting(*a: Any, **kw: Any) -> Any:  # noqa: ANN401
        attempts.append(1)
        return original(*a, **kw)

    slack_prompts.urllib.request.urlopen = counting  # type: ignore[assignment]
    try:
        with pytest.raises(SlackApiError):
            api.call("chat.postMessage", {"channel": CHANNEL})
    finally:
        slack_prompts.urllib.request.urlopen = original  # type: ignore[assignment]
    assert len(attempts) == 2


def test_failed_post_is_flagged_and_retried_later(
    db: psycopg.Connection, owner: UUID, r: redis.Redis, api: SlackWebClient, calls: FakeSlack
) -> None:
    ghost_id, _ = revision(db, owner)
    calls.script = [(200, {}, {"ok": False, "error": "not_in_channel"})]
    assert sync_prompt(db, r, api, CONFIG, ghost_id) == "failed"
    assert slack_prompts.prompt_failed_recently(r)
    # the ghost still exists and the sweep waits before trying again
    assert sync_owner_sandbox(db, r, api, CONFIG) == {}
    r.delete(f"dv:slack:prompt_retry:{ghost_id}")
    assert sync_owner_sandbox(db, r, api, CONFIG) == {ghost_id: "posted"}


def test_client_needs_token_and_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    assert slack_prompts.client_from_config(CONFIG) is None
    monkeypatch.setenv("SLACK_BOT_TOKEN", TOKEN)
    assert isinstance(slack_prompts.client_from_config(CONFIG), SlackWebClient)
    off = CONFIG.model_copy(update={"slack": CONFIG.slack.model_copy(update={"enabled": False})})
    assert slack_prompts.client_from_config(off) is None


# ---------------------------------------------------------------------------
# Wiring: the worker triggers the prompt after commit; beat schedules the sweep
# ---------------------------------------------------------------------------


def test_worker_posts_the_prompt_after_commit(
    db: psycopg.Connection, owner: UUID, r: redis.Redis, api: SlackWebClient, calls: FakeSlack
) -> None:
    message_id, _ = slack_message(db, owner)
    db.execute(
        "UPDATE messages SET text = %s WHERE message_id = %s",
        (json.loads(G01.read_text(encoding="utf-8"))["message_text"], message_id),
    )
    config = CONFIG.model_copy(
        update={
            "classifier": CONFIG.classifier.model_copy(
                update={
                    "candidates": CONFIG.classifier.candidates.model_copy(
                        update={"mode": "all_active"}
                    )
                }
            )
        }
    )
    results: list[str] = []
    deps = WorkerDeps(
        config=config,
        memory=InMemoryMemoryLayer(),
        client=RecordedModelClient.from_files(G01),
        enqueue_slack_prompt=lambda gid: results.append(sync_prompt(db, r, api, config, gid)),
    )
    with psycopg.connect(db.info.dsn) as worker_conn:
        outcome = process_message(worker_conn, message_id, deps)
    assert outcome.ghost_id is not None and results == ["posted"]
    [post] = calls.of("chat.postMessage")
    assert blocks_of(post, "actions")[0]["elements"][0]["value"] == outcome.ghost_id


def test_task_names_and_beat_schedule() -> None:
    from dv_api.worker import tasks

    assert slack_prompts.SYNC_TASK_NAME == "dv.slack_sync_prompt"
    assert worker_app.SLACK_PROMPT_SWEEP_TASK_NAME == slack_prompts.SWEEP_TASK_NAME
    assert worker_app.SLACK_PROMPT_SWEEP_SECONDS == slack_prompts.SYNC_INTERVAL_SECONDS
    registered = worker_app.celery_app.tasks
    assert tasks.slack_sync_prompt_task.name in registered
    assert tasks.slack_sync_prompts_task.name in registered
    schedule = worker_app.celery_app.conf.beat_schedule["sync-slack-prompts"]
    assert schedule["task"] == "dv.slack_sync_prompts"
