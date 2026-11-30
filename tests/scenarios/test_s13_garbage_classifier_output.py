"""S13 Garbage classifier output (seed/golden-cases.json ``scenario_cases``). Implemented by DV-031.

Steps:
    1. Stub the model to return prose instead of JSON

Expect:
    - Message dropped as not_decision
    - Logged, no ghost, no crash, ledger row counted

DV-031 covers the classifier half: the answer becomes not_decision, the drop is logged, nothing
raises and a counted ledger row is written. Storing the dropped status and the chat reply on the
message is ``process_message`` (DV-033), tested end to end below.
"""

import json
import logging
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from config_values import CONTRACT, ENV

from dv_api.candidates import retrieve_candidates
from dv_api.classifier import RecordedModelClient, classify_and_record
from dv_api.config import load_config
from dv_api.db.migrate import migrate
from dv_api.memory import InMemoryMemoryLayer
from dv_api.seed import load_moment, load_seed
from dv_api.worker.process import WorkerDeps, process_message

REPO = Path(__file__).resolve().parents[2]
FIXTURE = REPO / "tests" / "fixtures" / "classifier" / "s13_prose.json"
CONFIG = load_config(CONTRACT, ENV)


def test_s13_garbage_classifier_output(
    conn: psycopg.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    migrate(conn)
    seed = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
    sandbox = load_seed(conn, seed, now=load_moment({"SEED_CLOCK": "2026-12-02"})).sandbox_id
    conn.commit()
    client = RecordedModelClient.from_files(FIXTURE)
    text = json.loads(FIXTURE.read_text(encoding="utf-8"))["message_text"]
    settings = CONFIG.classifier.candidates.model_copy(update={"mode": "all_active"})
    found = retrieve_candidates(
        conn, InMemoryMemoryLayer(), sandbox, text, transaction_id=uuid4(), settings=settings
    )
    row = conn.execute(
        "INSERT INTO messages (sandbox_id, source, author_id, text, origin, transaction_id)"
        " VALUES (%s, 'sim', 'visitor', %s, 'external', %s) RETURNING message_id",
        (sandbox, text, uuid4()),
    ).fetchone()
    assert row is not None

    with caplog.at_level(logging.WARNING, logger="dv_api.classifier"):
        result = classify_and_record(
            conn,
            text,
            found.candidates,
            client=client,
            llm=CONFIG.llm,
            sandbox_id=sandbox,
            message_id=row[0],
        )
    conn.commit()

    assert (result.label, result.dropped, result.target_decision_id) == (
        "not_decision",
        "not_json",
        None,
    )
    assert "dropped as not_decision (not_json)" in caplog.text
    assert len(client.requests) == 1  # one model call
    ledger = conn.execute(
        "SELECT kind, message_id, tokens_in, tokens_out, cost_usd, counted FROM usage_ledger"
    ).fetchall()
    assert ledger == [("classify", row[0], 742, 38, Decimal("0.000093"), True)]
    assert conn.execute("SELECT sum(spent_usd) FROM daily_spend").fetchone() == (
        Decimal("0.000093"),
    )
    assert conn.execute("SELECT count(*) FROM ghosts").fetchone() == (0,)


def test_s13_message_is_dropped_end_to_end(conn: psycopg.Connection) -> None:
    """The worker half (DV-033): the message row ends dropped as not_decision, no ghost."""
    migrate(conn)
    seed = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
    sandbox = load_seed(conn, seed, now=load_moment({"SEED_CLOCK": "2026-12-02"})).sandbox_id
    text = json.loads(FIXTURE.read_text(encoding="utf-8"))["message_text"]
    row = conn.execute(
        "INSERT INTO messages (sandbox_id, source, author_id, text, origin, transaction_id)"
        " VALUES (%s, 'sim', 'visitor', %s, 'external', %s) RETURNING message_id",
        (sandbox, text, uuid4()),
    ).fetchone()
    assert row is not None
    conn.commit()
    deps = WorkerDeps(
        config=CONFIG,
        memory=InMemoryMemoryLayer(),  # no seed bank: recall fails over to all active
        client=RecordedModelClient.from_files(FIXTURE),
    )

    outcome = process_message(conn, row[0], deps)

    assert (outcome.status, outcome.reason, outcome.candidate_source) == (
        "dropped",
        "not_decision",
        "all_active",
    )
    assert conn.execute(
        "SELECT status::text, label, confidence, error FROM messages WHERE message_id = %s",
        (row[0],),
    ).fetchone() == ("dropped", "not_decision", 0.0, "not_decision")
    assert conn.execute(
        "SELECT counted FROM usage_ledger WHERE message_id = %s", (row[0],)
    ).fetchall() == [(True,)]
    assert conn.execute("SELECT count(*) FROM ghosts").fetchone() == (0,)
