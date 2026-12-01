"""Failure drills C1 and C2 (DV-074): ``ACCEPTANCE.md`` Script C.

C1, "stop the Hindsight container": the real ``HindsightMemoryLayer`` (built from the config's
``hindsight`` timeouts) points at a port nobody listens on, or at one that never answers. Recall
falls back to every active decision, the classifier and the ghost step still run, the sandbox is
told ``system.degraded`` (``memory_layer``) for the "memory layer is slow" badge, ``GET /health``
reports it, and nothing crashes.

C2, "make the model provider return errors": the real ``AnthropicModelClient`` talks to a local
server that answers 500 (no paid call). The message fails after the config's timeout and retries,
lands in ``dead_letters``, emits ``message.failed`` (``retryable``), is not charged to the meter,
and ``POST /messages/{message_id}/retry`` re-queues it.

Real Postgres and Redis; no model tokens are spent.
"""

import json
import os
import socket
import threading
import time
import uuid
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest
from config_values import CONTRACT, ENV
from drift.contract_tools import ContractClient, event_errors

from dv_api.classifier import AnthropicModelClient, RecordedModelClient
from dv_api.config import Config, load_config
from dv_api.db.migrate import migrate
from dv_api.main import app
from dv_api.memory import BankConfig, InMemoryMemoryLayer, memory_from_config
from dv_api.outbox import _envelope
from dv_api.seed import load_moment, load_seed
from dv_api.usage import read_usage
from dv_api.worker import tasks
from dv_api.worker.app import (
    HARD_LIMIT_GRACE_SECONDS,
    TASK_SOFT_TIME_LIMIT_SECONDS,
    TASK_TIME_LIMIT_SECONDS,
    TimeLimits,
    processing_abandoned_after_seconds,
    task_time_limits,
)
from dv_api.worker.process import ClaimedMessage, WorkerDeps, process_message
from dv_api.worker.sweep import requeue_stale

REPO = Path(__file__).resolve().parent.parent
SEED = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
CLOCK = load_moment({"SEED_CLOCK": "2026-12-02"})
CONFIG = load_config(CONTRACT, ENV)
G01 = REPO / "tests" / "fixtures" / "worker" / "g01_revision.json"
G01_TEXT = json.loads(G01.read_text(encoding="utf-8"))["message_text"]
SESSION = "/delphisvision/api/v1/session"
HEALTH = "/delphisvision/api/v1/health"


def retry_url(message_id: object) -> str:
    return f"/delphisvision/api/v1/messages/{message_id}/retry"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def sandbox(conn: psycopg.Connection) -> UUID:
    migrate(conn)
    sandbox_id = load_seed(conn, SEED, now=CLOCK).sandbox_id
    conn.execute(
        "INSERT INTO sessions (sandbox_id, ip_hash) VALUES (%s, 'drill-ip')", (sandbox_id,)
    )
    conn.commit()
    return sandbox_id


def add_message(
    conn: psycopg.Connection, sandbox: UUID, text: str = G01_TEXT, *, age: int = 0
) -> UUID:
    row = conn.execute(
        "INSERT INTO messages (sandbox_id, source, author_id, text, origin, transaction_id,"
        " created_at) VALUES (%s, 'sim', 'visitor', %s, 'external', %s,"
        " now() - %s * interval '1 second') RETURNING message_id",
        (sandbox, text, uuid.uuid4(), age),
    ).fetchone()
    assert row is not None
    conn.commit()
    return row[0]


def sandbox_events(conn: psycopg.Connection, sandbox: UUID, kind: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT seq, type, transaction_id, origin::text, caused_by_visitor, payload, ts"
        " FROM event_log WHERE sandbox_id = %s ORDER BY seq",
        (sandbox,),
    ).fetchall()
    conn.commit()
    envelopes = [_envelope(sandbox, row) for row in rows]
    for envelope in envelopes:
        assert event_errors(envelope) == []
    return [e for e in envelopes if e["type"] == kind]


def status_of(conn: psycopg.Connection, message_id: UUID) -> str:
    row = conn.execute(
        "SELECT status::text FROM messages WHERE message_id = %s", (message_id,)
    ).fetchone()
    conn.commit()
    assert row is not None
    return str(row[0])


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def hindsight_at(url: str) -> Any:  # noqa: ANN401 - the MemoryLayer the worker gets
    """The production adapter, with the config's timeouts and retries, at ``url``."""
    return memory_from_config(CONFIG.hindsight.model_copy(update={"base_url": url}))


@pytest.fixture
def stopped_hindsight() -> str:
    """Hindsight's container is stopped: connections are refused."""
    return f"http://127.0.0.1:{free_port()}"


@pytest.fixture
def hung_hindsight() -> Iterator[str]:
    """Hindsight is overloaded: connections open but no reply comes."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen(16)  # never accepted: the kernel completes the handshake, nobody answers
        yield f"http://127.0.0.1:{s.getsockname()[1]}"


class Ghosts:
    """Stands in for DV-040's ``propose_ghost``: records each proposal it is asked for."""

    def __init__(self) -> None:
        self.proposed: list[tuple[str, str | None, tuple[str, ...]]] = []

    def __call__(self, conn: psycopg.Connection, m: ClaimedMessage, r: Any, s: Any) -> str:  # noqa: ANN401
        ids = tuple(c.decision_id for c in s.candidates)
        self.proposed.append((s.source, r.target_decision_id, ids))
        return f"G-{len(self.proposed)}"


# ---------------------------------------------------------------------------
# C1: stop the Hindsight container
# ---------------------------------------------------------------------------


def test_c1_hindsight_stopped_falls_back_and_raises_the_badge(
    conn: psycopg.Connection, sandbox: UUID, stopped_hindsight: str
) -> None:
    message_id = add_message(conn, sandbox)
    ghosts = Ghosts()
    worker = WorkerDeps(
        config=CONFIG,
        memory=hindsight_at(stopped_hindsight),
        client=RecordedModelClient.from_files(G01),
        propose_ghost=ghosts,
    )
    started = time.monotonic()
    outcome = process_message(conn, message_id, worker)

    # recall falls back to all-active candidates and the ghost still appears; no crash
    assert time.monotonic() - started < CONFIG.classifier.candidates.recall_timeout_seconds + 2
    assert (outcome.status, outcome.candidate_source, outcome.ghost_id) == (
        "processed",
        "all_active",
        "G-1",
    )
    assert ghosts.proposed[0][:2] == ("all_active", "D-004")
    assert "D-004" in ghosts.proposed[0][2]
    assert len(ghosts.proposed[0][2]) <= CONFIG.classifier.candidates.max_all_active
    # the badge: one system.degraded for the memory layer
    degraded = sandbox_events(conn, sandbox, "system.degraded")
    assert [e["payload"] for e in degraded] == [{"component": "memory_layer", "state": "down"}]
    assert degraded[0]["origin"] == "system"
    # the message is charged normally: the outage did not fail it
    assert status_of(conn, message_id) == "processed"
    assert sandbox_events(conn, sandbox, "message.failed") == []

    # a second message during the outage does not repeat the badge event
    process_message(conn, add_message(conn, sandbox), worker)
    assert len(sandbox_events(conn, sandbox, "system.degraded")) == 1

    # Hindsight is back: the badge clears with state ok
    back = InMemoryMemoryLayer()
    back.create_bank("dv-seed", BankConfig())
    worker.memory = back
    process_message(conn, add_message(conn, sandbox), worker)
    states = [e["payload"]["state"] for e in sandbox_events(conn, sandbox, "system.degraded")]
    assert states == ["down", "ok"]


def test_c1_hindsight_hung_hits_the_recall_deadline_and_shows_slow(
    conn: psycopg.Connection, sandbox: UUID, hung_hindsight: str
) -> None:
    message_id = add_message(conn, sandbox)
    worker = WorkerDeps(
        config=CONFIG,
        memory=hindsight_at(hung_hindsight),
        client=RecordedModelClient.from_files(G01),
        propose_ghost=Ghosts(),
    )
    started = time.monotonic()
    outcome = process_message(conn, message_id, worker)
    elapsed = time.monotonic() - started

    deadline = CONFIG.classifier.candidates.recall_timeout_seconds
    # the adapter alone would wait hindsight.timeout_seconds twice; recall gives up at its deadline
    assert deadline <= elapsed < deadline + 2 < CONFIG.hindsight.timeout_seconds * 2
    assert (outcome.status, outcome.candidate_source) == ("processed", "all_active")
    degraded = sandbox_events(conn, sandbox, "system.degraded")
    assert [e["payload"] for e in degraded] == [{"component": "memory_layer", "state": "slow"}]


@pytest.fixture
def api(db_url: str, config_env: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[ContractClient]:
    monkeypatch.setenv("DATABASE_URL", db_url)
    with psycopg.connect(db_url, autocommit=True) as c:
        migrate(c)
        load_seed(c, SEED, now=CLOCK)
    with ContractClient(app, base_url="https://app.test", client=("172.18.0.9", 40000)) as client:
        yield client


def test_c1_health_reports_the_memory_layer(
    api: ContractClient, stopped_hindsight: str, hung_hindsight: str
) -> None:
    app.state.memory = hindsight_at(stopped_hindsight)
    assert api.get(HEALTH).json()["memory_layer"] == "down"
    app.state.memory = hindsight_at(hung_hindsight)
    assert api.get(HEALTH).json()["memory_layer"] == "slow"
    app.state.memory = InMemoryMemoryLayer()
    assert api.get(HEALTH).json()["memory_layer"] == "ok"


# ---------------------------------------------------------------------------
# C2: make the model provider return errors
# ---------------------------------------------------------------------------


class _Failing(BaseHTTPRequestHandler):
    hits = 0

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        type(self).hits += 1
        self.rfile.read(int(self.headers.get("content-length") or 0))
        body = json.dumps({"type": "error", "error": {"type": "api_error", "message": "boom"}})
        self.send_response(500)
        self.send_header("content-type", "application/json")
        self.send_header("retry-after-ms", "10")  # keep the SDK's backoff short in the test
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def failing_provider(monkeypatch: pytest.MonkeyPatch) -> Iterator[type[_Failing]]:
    """A model provider that answers every call with HTTP 500."""
    handler = type("Failing", (_Failing,), {"hits": 0})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "drill-key-not-a-secret")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    no_proxy = ",".join(filter(None, [os.environ.get("NO_PROXY"), "127.0.0.1", "localhost"]))
    monkeypatch.setenv("NO_PROXY", no_proxy)
    monkeypatch.setenv("no_proxy", no_proxy)
    try:
        yield handler
    finally:
        server.shutdown()
        server.server_close()


def all_active(config: Config = CONFIG) -> Config:
    candidates = config.classifier.candidates.model_copy(update={"mode": "all_active"})
    return config.model_copy(
        update={"classifier": config.classifier.model_copy(update={"candidates": candidates})}
    )


def test_c2_provider_errors_dead_letter_without_charging(
    conn: psycopg.Connection, sandbox: UUID, failing_provider: type[_Failing]
) -> None:
    message_id = add_message(conn, sandbox)
    worker = WorkerDeps(
        config=all_active(),
        memory=InMemoryMemoryLayer(),
        client=AnthropicModelClient(CONFIG.llm),  # timeout and retries from llm
    )
    outcome = process_message(conn, message_id, worker)

    # short timeout plus llm.retries retries inside the client, then fail (no pipeline retry)
    assert failing_provider.hits == 1 + CONFIG.llm.retries
    assert (outcome.status, outcome.reason) == ("failed", "model_error")
    assert status_of(conn, message_id) == "failed"
    # the dead letter queue
    assert conn.execute(
        "SELECT task, error, payload->>'reason', resolved_at FROM dead_letters"
        " WHERE message_id = %s",
        (message_id,),
    ).fetchall() == [
        ("dv.process_message", "ModelCallError: rejected: HTTP 500", "model_error", None)
    ]
    # "couldn't process, try again": the chat's retry button reads retryable
    failed = sandbox_events(conn, sandbox, "message.failed")
    assert [e["payload"] for e in failed] == [
        {"message_id": str(message_id), "reason": "model_error", "retryable": True}
    ]
    # the meter is not charged for the failure
    assert conn.execute(
        "SELECT counted FROM usage_ledger WHERE message_id = %s", (message_id,)
    ).fetchall() == [(False,)]
    session = conn.execute(
        "SELECT session_id FROM sessions WHERE sandbox_id = %s", (sandbox,)
    ).fetchone()
    assert session is not None
    usage = read_usage(conn, session[0], CONFIG.budget)
    assert usage.used_usd == 0 and usage.state == "ok"
    assert sandbox_events(conn, sandbox, "usage.updated") == []


class Enqueued(list[UUID]):
    def __call__(self, message_id: UUID) -> None:
        self.append(message_id)


@pytest.fixture
def visitor(api: ContractClient, db_url: str) -> Iterator[tuple[ContractClient, UUID, Enqueued]]:
    """A visitor with a session; yields the client, its sandbox and the fake enqueuer."""
    memory = InMemoryMemoryLayer()
    memory.create_bank("dv-seed", BankConfig())
    app.state.memory = memory
    enqueued = Enqueued()
    app.state.enqueue_message = enqueued
    api.headers["X-Forwarded-For"] = f"203.0.113.{uuid.uuid4().int % 250 + 1}"
    assert api.post(SESSION).status_code == 200
    session_id = api.cookies.get(CONFIG.sessions.cookie_name)
    with psycopg.connect(db_url, autocommit=True) as c:
        row = c.execute(
            "SELECT sandbox_id FROM sessions WHERE session_id = %s", (session_id,)
        ).fetchone()
    assert row is not None
    yield api, row[0], enqueued


def test_c2_retry_requeues_the_failed_message_and_charges_once(
    visitor: tuple[ContractClient, UUID, Enqueued],
    db_url: str,
    failing_provider: type[_Failing],
) -> None:
    client, sandbox, enqueued = visitor
    with psycopg.connect(db_url) as conn:
        message_id = add_message(conn, sandbox)
        failing = WorkerDeps(
            config=all_active(), memory=app.state.memory, client=AnthropicModelClient(CONFIG.llm)
        )
        assert process_message(conn, message_id, failing).status == "failed"

        # the retry button
        response = client.post(retry_url(message_id))
        assert response.status_code == 202
        assert enqueued == [message_id]
        assert status_of(conn, message_id) == "queued"
        assert conn.execute(
            "SELECT resolved_at IS NOT NULL FROM dead_letters WHERE message_id = %s",
            (message_id,),
        ).fetchall() == [(True,)]
        # idempotent: a double click queues nothing more
        assert client.post(retry_url(message_id)).status_code == 202
        assert enqueued == [message_id]

        # the provider is back; the worker picks the retry up and charges it once
        healed = WorkerDeps(
            config=all_active(),
            memory=app.state.memory,
            client=RecordedModelClient.from_files(G01),
        )
        assert process_message(conn, message_id, healed).status == "processed"
        assert conn.execute(
            "SELECT counted FROM usage_ledger WHERE message_id = %s ORDER BY id", (message_id,)
        ).fetchall() == [(False,), (True,)]
        conn.commit()

        # a processed message cannot be retried; an unknown one is 404
        assert client.post(retry_url(message_id)).status_code == 409
        assert client.post(retry_url(uuid.uuid4())).status_code == 404
        assert enqueued == [message_id]


def test_c2_retry_is_scoped_to_the_visitor_and_rate_limited(
    visitor: tuple[ContractClient, UUID, Enqueued], db_url: str
) -> None:
    client, sandbox, enqueued = visitor
    with psycopg.connect(db_url, autocommit=True) as conn:
        migrate(conn)
        other = conn.execute(
            "SELECT sandbox_id FROM sandboxes WHERE sandbox_id <> %s LIMIT 1", (sandbox,)
        ).fetchone()
        assert other is not None
        theirs = add_message(conn, other[0])
        mine = add_message(conn, sandbox)
        conn.execute("UPDATE messages SET status = 'failed'")

    # another sandbox's message is unknown to this visitor
    assert client.post(retry_url(theirs)).status_code == 404
    # a retry counts as a message for the rate limit
    limits = app.state.config.rate_limits.model_copy(update={"messages_per_session_per_minute": 1})
    app.state.config = app.state.config.model_copy(update={"rate_limits": limits})
    try:
        assert client.post(retry_url(mine)).status_code == 202
        with psycopg.connect(db_url, autocommit=True) as conn:
            conn.execute("UPDATE messages SET status = 'failed' WHERE message_id = %s", (mine,))
        refused = client.post(retry_url(mine))
        assert refused.status_code == 429
        assert refused.json()["code"] == "rate_limited" and "Retry-After" in refused.headers
    finally:
        app.state.config = CONFIG
    assert enqueued == [mine]
    # without a session there is nothing to retry
    client.cookies.clear()
    assert client.post(retry_url(mine)).status_code == 404


# ---------------------------------------------------------------------------
# Celery limits from the config, and the sweep after a retry
# ---------------------------------------------------------------------------


def test_celery_time_limits_follow_the_config() -> None:
    limits = task_time_limits(CONFIG)
    # recall deadline 2 s + classifier 8 s x 2 tries, x 2 attempts, + slack
    assert limits == TimeLimits(soft=46, hard=46 + HARD_LIMIT_GRACE_SECONDS)
    assert (TASK_SOFT_TIME_LIMIT_SECONDS, TASK_TIME_LIMIT_SECONDS) == (limits.soft, limits.hard)
    slower = CONFIG.model_copy(
        update={"llm": CONFIG.llm.model_copy(update={"timeout_seconds": 20, "retries": 0})}
    )
    assert task_time_limits(slower).soft == 2 + 20 + 10
    assert task_time_limits(all_active(slower)).soft == 20 + 10


def test_worker_init_applies_config_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    slower = CONFIG.model_copy(
        update={"llm": CONFIG.llm.model_copy(update={"timeout_seconds": 30})}
    )
    monkeypatch.setattr(
        tasks,
        "worker_deps",
        lambda: WorkerDeps(config=slower, memory=InMemoryMemoryLayer(), client=None),  # type: ignore[arg-type]
    )
    task = tasks.process_message_task
    monkeypatch.setattr(task, "soft_time_limit", task.soft_time_limit)
    monkeypatch.setattr(task, "time_limit", task.time_limit)
    conf = tasks.celery_app.conf
    before = (conf.task_soft_time_limit, conf.task_time_limit)
    try:
        tasks.configure_worker()
        expected = task_time_limits(slower)
        assert (task.soft_time_limit, task.time_limit) == (expected.soft, expected.hard)
        assert (conf.task_soft_time_limit, conf.task_time_limit) == (expected.soft, expected.hard)
    finally:
        conf.task_soft_time_limit, conf.task_time_limit = before


def test_sweep_measures_a_retried_message_from_its_retry(
    conn: psycopg.Connection, sandbox: UUID
) -> None:
    old = add_message(conn, sandbox, age=3600)
    conn.execute("UPDATE messages SET status = 'processing' WHERE message_id = %s", (old,))
    conn.execute(
        "INSERT INTO dead_letters (sandbox_id, message_id, task, error, resolved_at)"
        " VALUES (%s, %s, 'dv.process_message', 'model_error', now())",
        (sandbox, old),
    )
    conn.commit()
    abandoned_after = processing_abandoned_after_seconds(task_time_limits(CONFIG))
    sent: list[UUID] = []
    result = requeue_stale(
        conn, sent.append, queued_after_seconds=60, processing_after_seconds=abandoned_after
    )
    assert result.failed == [] and status_of(conn, old) == "processing"

    # once the retry itself is older than the limit, it is abandoned like any other
    conn.execute(
        "UPDATE dead_letters SET resolved_at = now() - interval '1 hour' WHERE message_id = %s",
        (old,),
    )
    conn.commit()
    result = requeue_stale(
        conn, sent.append, queued_after_seconds=60, processing_after_seconds=abandoned_after
    )
    assert result.failed == [old] and sent == []
