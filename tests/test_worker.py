"""The message worker (DV-033): ``process_message`` steps a to i, failures, and the stale sweep.

Real Postgres with the real seed; Hindsight is faked at the ``MemoryLayer`` protocol and the model
replays recorded fixtures, so no test spends tokens.
"""

import json
import os
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from config_values import CONTRACT, ENV
from drift.contract_tools import event_errors

from dv_api import enqueue
from dv_api.candidates import CandidateSet
from dv_api.classifier import (
    ClassifierResult,
    ModelCallError,
    ModelReply,
    ModelRequest,
    RecordedModelClient,
)
from dv_api.config import Config, load_config
from dv_api.db.migrate import migrate
from dv_api.memory import Candidate, InMemoryMemoryLayer
from dv_api.outbox import _envelope, redis_client, stream_key
from dv_api.seed import load_moment, load_seed
from dv_api.worker import tasks
from dv_api.worker.process import ClaimedMessage, WorkerDeps, process_message
from dv_api.worker.sweep import requeue_stale

REPO = Path(__file__).resolve().parent.parent
FIXTURES = REPO / "tests" / "fixtures"
SEED = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
CLOCK = load_moment({"SEED_CLOCK": "2026-12-02"})
BASE = load_config(CONTRACT, ENV)
# Most tests skip recall (the fake has no seed bank); test_recall_candidates_reach_the_hook uses it.
CONFIG = BASE.model_copy(
    update={
        "classifier": BASE.classifier.model_copy(
            update={
                "candidates": BASE.classifier.candidates.model_copy(update={"mode": "all_active"})
            }
        )
    }
)
G01 = FIXTURES / "worker" / "g01_revision.json"
G01_TEXT = json.loads(G01.read_text(encoding="utf-8"))["message_text"]
G24 = FIXTURES / "classifier" / "g24.json"
G24_TEXT = json.loads(G24.read_text(encoding="utf-8"))["message_text"]


@pytest.fixture
def sandbox(conn: psycopg.Connection) -> Iterator[UUID]:
    migrate(conn)
    sandbox_id = load_seed(conn, SEED, now=CLOCK).sandbox_id
    conn.execute("INSERT INTO sessions (sandbox_id, ip_hash) VALUES (%s, 'test-ip')", (sandbox_id,))
    conn.commit()
    yield sandbox_id


def add_message(conn: psycopg.Connection, sandbox: UUID, text: str, *, age: int = 0) -> UUID:
    row = conn.execute(
        "INSERT INTO messages (sandbox_id, source, author_id, text, origin, transaction_id,"
        " created_at) VALUES (%s, 'sim', 'visitor', %s, 'external', %s,"
        " now() - %s * interval '1 second') RETURNING message_id",
        (sandbox, text, uuid4(), age),
    ).fetchone()
    assert row is not None
    conn.commit()
    return row[0]


def reply(label: str, confidence: float, **fields: Any) -> dict[str, Any]:  # noqa: ANN401
    answer = {"label": label, "target_decision_id": None, "confidence": confidence}
    answer |= {"statement": None, "title": None, "team": None} | fields
    return {"text": json.dumps(answer), "tokens_in": 700, "tokens_out": 30}


def deps(client: Any, config: Config = CONFIG, **kw: Any) -> WorkerDeps:  # noqa: ANN401
    return WorkerDeps(config=config, memory=InMemoryMemoryLayer(), client=client, **kw)


def message_row(conn: psycopg.Connection, message_id: UUID) -> tuple[Any, ...]:
    row = conn.execute(
        "SELECT status::text, label, target_decision_id, confidence, error, counted_in_meter,"
        " processed_at IS NOT NULL FROM messages WHERE message_id = %s",
        (message_id,),
    ).fetchone()
    assert row is not None
    return tuple(row)


def events(conn: psycopg.Connection, sandbox: UUID) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT seq, type, transaction_id, origin::text, caused_by_visitor, payload, ts"
        " FROM event_log WHERE sandbox_id = %s ORDER BY seq",
        (sandbox,),
    ).fetchall()
    envelopes = [_envelope(sandbox, row) for row in rows]
    for envelope in envelopes:
        assert event_errors(envelope) == []
    return envelopes


class FlakyClient:
    """Fails with ``error`` for the first ``failures`` calls, then replays ``ok``."""

    def __init__(
        self, error: Exception, failures: int, ok: RecordedModelClient | None = None
    ) -> None:
        self.error, self.failures, self.ok, self.calls = error, failures, ok, 0

    def complete(self, request: ModelRequest) -> ModelReply:
        self.calls += 1
        if self.calls <= self.failures or self.ok is None:
            raise self.error
        return self.ok.complete(request)


def test_message_gets_label_and_confidence(conn: psycopg.Connection, sandbox: UUID) -> None:
    """Done when: a message produces a message row with label and confidence."""
    message_id = add_message(conn, sandbox, G01_TEXT)
    seen: list[tuple[ClaimedMessage, ClassifierResult, CandidateSet]] = []

    def hook(
        c: psycopg.Connection, m: ClaimedMessage, r: ClassifierResult, s: CandidateSet
    ) -> None:
        seen.append((m, r, s))
        return None

    client = RecordedModelClient.from_files(G01)
    outcome = process_message(conn, message_id, deps(client, propose_ghost=hook))

    assert (outcome.status, outcome.label, outcome.target_decision_id) == (
        "processed",
        "revision",
        "D-004",
    )
    assert message_row(conn, message_id) == (
        "processed",
        "revision",
        "D-004",
        pytest.approx(0.78),
        None,
        True,
        True,
    )
    assert len(client.requests) == 1
    # the ghost hook got the claimed message, the result and how the candidates were found
    [(message, result, found)] = seen
    assert message.message_id == message_id and result.statement is not None
    assert found.source == "all_active" and "D-004" in outcome.candidate_ids
    # ledger row, meter and usage.updated
    ledger = conn.execute(
        "SELECT kind, counted, cost_usd FROM usage_ledger WHERE message_id = %s", (message_id,)
    ).fetchall()
    assert ledger == [("classify", True, Decimal("0.000097"))]
    assert conn.execute(
        "SELECT messages_counted FROM sessions WHERE sandbox_id = %s", (sandbox,)
    ).fetchone() == (1,)
    [usage] = [e for e in events(conn, sandbox) if e["type"] == "usage.updated"]
    assert usage["payload"]["state"] == "ok" and usage["payload"]["used"] == pytest.approx(9.7e-5)


def test_recall_candidates_reach_the_hook(conn: psycopg.Connection, sandbox: UUID) -> None:
    class Recall(InMemoryMemoryLayer):
        def recall_candidates(self, bank_id: str, *, query: str, k: int = 3) -> list[Candidate]:
            return [Candidate("D-004", None, 1), Candidate("D-008", None, 2)][:k]

    message_id = add_message(conn, sandbox, G01_TEXT)
    sources: list[str] = []
    worker = WorkerDeps(
        config=BASE,
        memory=Recall(),
        client=RecordedModelClient.from_files(G01),
        propose_ghost=lambda c, m, r, s: sources.append(s.source),
    )
    outcome = process_message(conn, message_id, worker)
    assert (outcome.status, outcome.candidate_source) == ("processed", "recall")
    assert outcome.candidate_ids == ("D-004", "D-008") and sources == ["recall"]


def test_not_a_decision_is_dropped_with_label(conn: psycopg.Connection, sandbox: UUID) -> None:
    message_id = add_message(conn, sandbox, G24_TEXT)
    hook_calls: list[object] = []
    outcome = process_message(
        conn,
        message_id,
        deps(
            RecordedModelClient.from_files(G24),
            propose_ghost=lambda *a: hook_calls.append(a),
        ),
    )
    assert (outcome.status, outcome.reason) == ("dropped", "not_decision")
    assert message_row(conn, message_id)[:5] == (
        "dropped",
        "not_decision",
        None,
        pytest.approx(0.99),
        "not_decision",
    )
    assert hook_calls == []
    assert conn.execute(
        "SELECT counted FROM usage_ledger WHERE message_id = %s", (message_id,)
    ).fetchall() == [(True,)]


def test_below_floor_is_dropped(conn: psycopg.Connection, sandbox: UUID) -> None:
    text = "Maybe we ship a mobile app at some point"
    message_id = add_message(conn, sandbox, text)
    client = RecordedModelClient(
        [
            {
                "message_text": text,
                "reply": reply(
                    "new_decision", 0.3, statement="Ship a mobile app.", title="Mobile app"
                ),
            }
        ]
    )
    outcome = process_message(conn, message_id, deps(client))
    assert (outcome.status, outcome.reason) == ("dropped", "below_floor")
    assert message_row(conn, message_id)[:5] == (
        "dropped",
        "new_decision",
        None,
        pytest.approx(0.3),
        "below_floor",
    )


def test_pending_cap_drops_without_charging(conn: psycopg.Connection, sandbox: UUID) -> None:
    earlier = add_message(conn, sandbox, "earlier")
    conn.execute(
        "INSERT INTO ghosts (ghost_id, sandbox_id, kind, message_id, proposed_text,"
        " proposed_title, confidence, expires_at) VALUES ('gh_000000000001', %s,"
        " 'new_decision', %s, 'x', 'x', 0.9, now() + interval '10 minutes')",
        (sandbox, earlier),
    )
    conn.commit()
    capped = CONFIG.model_copy(
        update={"review": CONFIG.review.model_copy(update={"max_pending_ghosts_per_sandbox": 1})}
    )
    message_id = add_message(conn, sandbox, G01_TEXT)
    outcome = process_message(conn, message_id, deps(RecordedModelClient.from_files(G01), capped))
    assert (outcome.status, outcome.reason) == ("dropped", "pending_cap")
    status, label, _, _, error, counted, _ = message_row(conn, message_id)
    assert (status, label, error, counted) == ("dropped", "revision", "pending_cap", False)
    assert conn.execute(
        "SELECT counted FROM usage_ledger WHERE message_id = %s", (message_id,)
    ).fetchall() == [(False,)]
    usage = [e["payload"] for e in events(conn, sandbox) if e["type"] == "usage.updated"]
    assert usage[-1]["used"] == 0


def test_claim_processes_a_message_once(conn: psycopg.Connection, sandbox: UUID) -> None:
    message_id = add_message(conn, sandbox, G01_TEXT)
    client = RecordedModelClient.from_files(G01)
    assert process_message(conn, message_id, deps(client)).status == "processed"
    assert process_message(conn, message_id, deps(client)).status == "skipped"
    assert process_message(conn, uuid4(), deps(client)).status == "skipped"
    assert len(client.requests) == 1


def test_model_failure_goes_to_dead_letters(conn: psycopg.Connection, sandbox: UUID) -> None:
    message_id = add_message(conn, sandbox, G01_TEXT)
    client = FlakyClient(ModelCallError("timeout", "APITimeoutError"), failures=99)
    outcome = process_message(conn, message_id, deps(client))

    # the client already retried (llm.retries), so the worker does not call again
    assert (outcome.status, outcome.reason, client.calls) == ("failed", "timeout", 1)
    assert message_row(conn, message_id)[:5] == ("failed", None, None, None, "timeout")
    assert conn.execute(
        "SELECT task, error, attempts, payload->>'reason' FROM dead_letters WHERE message_id = %s",
        (message_id,),
    ).fetchall() == [
        ("dv.process_message", "ModelCallError: timeout: APITimeoutError", 1, "timeout")
    ]
    assert conn.execute(
        "SELECT counted, tokens_in FROM usage_ledger WHERE message_id = %s", (message_id,)
    ).fetchall() == [(False, 0)]
    failed = [e for e in events(conn, sandbox) if e["type"] == "message.failed"]
    assert [e["payload"] for e in failed] == [
        {"message_id": str(message_id), "reason": "timeout", "retryable": True}
    ]


def test_model_provider_state_reaches_the_sandbox(conn: psycopg.Connection, sandbox: UUID) -> None:
    """``system.degraded`` (``model_provider``) once per change, for the health badge (DV-075)."""
    for error in (ModelCallError("timeout", "APITimeoutError"), ModelCallError("api", "500")):
        process_message(conn, add_message(conn, sandbox, G01_TEXT), deps(FlakyClient(error, 9)))
    process_message(
        conn, add_message(conn, sandbox, G01_TEXT), deps(RecordedModelClient.from_files(G01))
    )
    process_message(
        conn, add_message(conn, sandbox, G01_TEXT), deps(RecordedModelClient.from_files(G01))
    )
    degraded = [e["payload"] for e in events(conn, sandbox) if e["type"] == "system.degraded"]
    assert degraded == [
        {"component": "model_provider", "state": "slow"},
        {"component": "model_provider", "state": "down"},
        {"component": "model_provider", "state": "ok"},
    ]


def test_transient_error_is_retried_once(conn: psycopg.Connection, sandbox: UUID) -> None:
    message_id = add_message(conn, sandbox, G01_TEXT)
    client = FlakyClient(RuntimeError("blip"), failures=1, ok=RecordedModelClient.from_files(G01))
    outcome = process_message(conn, message_id, deps(client))
    assert (outcome.status, outcome.attempts, client.calls) == ("processed", 2, 2)
    assert conn.execute(
        "SELECT count(*) FROM usage_ledger WHERE message_id = %s", (message_id,)
    ).fetchone() == (1,)


def test_persistent_error_fails_after_one_retry(conn: psycopg.Connection, sandbox: UUID) -> None:
    message_id = add_message(conn, sandbox, G01_TEXT)
    client = FlakyClient(RuntimeError("secret visitor text"), failures=99)
    outcome = process_message(conn, message_id, deps(client))
    assert (outcome.status, outcome.reason, outcome.attempts) == ("failed", "model_error", 2)
    assert conn.execute(
        "SELECT error, attempts FROM dead_letters WHERE message_id = %s", (message_id,)
    ).fetchall() == [("RuntimeError", 2)]


def test_sweep_requeues_stale_queued_and_fails_abandoned(
    conn: psycopg.Connection, sandbox: UUID
) -> None:
    stale = add_message(conn, sandbox, "stale", age=300)
    fresh = add_message(conn, sandbox, "fresh")
    abandoned = add_message(conn, sandbox, "abandoned", age=900)
    conn.execute("UPDATE messages SET status = 'processing' WHERE message_id = %s", (abandoned,))
    conn.commit()
    sent: list[UUID] = []
    result = requeue_stale(conn, sent.append, queued_after_seconds=60, processing_after_seconds=600)
    assert sent == [stale] and result.requeued == [stale] and fresh not in sent
    assert result.failed == [abandoned]
    assert message_row(conn, abandoned)[0] == "failed"
    assert conn.execute("SELECT message_id FROM dead_letters").fetchall() == [(abandoned,)]
    # a re-enqueued message that a worker already took is skipped by the claim
    client = RecordedModelClient([{"message_text": "stale", "reply": reply("not_decision", 0.9)}])
    assert process_message(conn, stale, deps(client)).status == "dropped"
    assert process_message(conn, stale, deps(client)).status == "skipped"


def test_celery_task_and_enqueue(
    conn: psycopg.Connection, sandbox: UUID, db_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    message_id = add_message(conn, sandbox, G01_TEXT)
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setattr(tasks, "worker_deps", lambda: deps(RecordedModelClient.from_files(G01)))
    sent: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(tasks.celery_app, "send_task", lambda name, args: sent.append((name, args)))

    enqueue.enqueue_process_message(message_id)
    assert sent == [("dv.process_message", [str(message_id)])]

    result = tasks.process_message_task.apply(args=[str(message_id)])
    assert result.get() == "processed"
    assert message_row(conn, message_id)[:2] == ("processed", "revision")

    stale = add_message(conn, sandbox, "stale", age=300)
    assert tasks.sweep_stale_messages.apply().get() == 1
    assert sent[-1] == ("dv.process_message", [str(stale)])


def test_events_are_published_after_commit(conn: psycopg.Connection, sandbox: UUID) -> None:
    if not os.environ.get("REDIS_URL"):
        pytest.skip("REDIS_URL not set")
    r = redis_client()
    try:
        message_id = add_message(conn, sandbox, G01_TEXT)
        process_message(conn, message_id, deps(RecordedModelClient.from_files(G01), redis=r))
        entries = r.xrange(stream_key(sandbox))
        types = [json.loads(fields[b"data"])["type"] for _, fields in entries]
        assert "usage.updated" in types
        assert conn.execute(
            "SELECT count(*) FROM event_log WHERE sandbox_id = %s AND published_at IS NULL",
            (sandbox,),
        ).fetchone() == (0,)
    finally:
        r.delete(stream_key(sandbox))
        r.close()
