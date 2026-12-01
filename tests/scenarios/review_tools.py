"""Helpers for the approve scenarios (S04, S05, S07, S08, S14): a seeded sandbox and a golden
message turned into a ghost through the real worker, with the golden case's ``example_output``
as the recorded classifier reply (no model is called)."""

import json
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
from config_values import CONTRACT, ENV
from drift.contract_tools import event_errors

from dv_api.classifier import RecordedModelClient
from dv_api.config import load_config
from dv_api.db.migrate import migrate
from dv_api.memory import InMemoryMemoryLayer
from dv_api.outbox import _envelope
from dv_api.seed import load_moment, load_seed
from dv_api.worker.process import WorkerDeps, process_message

REPO = Path(__file__).resolve().parents[2]
SEED = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
GOLDEN = json.loads((REPO / "seed" / "golden-cases.json").read_text(encoding="utf-8"))
CASES = {c["id"]: c for c in GOLDEN["message_cases"]}
CONFIG = load_config(CONTRACT, ENV)
SEED_MOMENT = load_moment({"SEED_CLOCK": "2026-12-02"})


def seeded(conn: psycopg.Connection) -> UUID:
    """Migrate and load the seed; returns the seed sandbox (used as the visitor's here)."""
    migrate(conn)
    sandbox = load_seed(conn, SEED, now=SEED_MOMENT).sandbox_id
    conn.commit()
    return sandbox


def golden_ghost(
    conn: psycopg.Connection, sandbox: UUID, case_id: str, author: str = "visitor"
) -> tuple[str, UUID]:
    """Golden message ``case_id`` through ``process_message``; returns (ghost_id, message_id)."""
    case = CASES[case_id]
    reply = {"text": json.dumps(case["example_output"]), "tokens_in": 760, "tokens_out": 40}
    worker = WorkerDeps(
        config=CONFIG,
        memory=InMemoryMemoryLayer(),  # no bank: candidates fall back to all active
        client=RecordedModelClient([{"message_text": case["text"], "reply": reply}]),
    )
    row = conn.execute(
        "INSERT INTO messages (sandbox_id, source, author_id, text, origin, transaction_id)"
        " VALUES (%s, 'sim', %s, %s, 'external', %s) RETURNING message_id",
        (sandbox, author, case["text"], uuid4()),
    ).fetchone()
    assert row is not None
    conn.commit()
    outcome = process_message(conn, row[0], worker)
    assert outcome.status == "processed" and outcome.ghost_id is not None, outcome
    conn.commit()
    return outcome.ghost_id, row[0]


def events_after(conn: psycopg.Connection, sandbox: UUID, after: int) -> list[dict[str, Any]]:
    """Envelopes with ``seq`` > ``after``, each checked against events.schema.json."""
    rows = conn.execute(
        "SELECT seq, type, transaction_id, origin::text, caused_by_visitor, payload, ts"
        " FROM event_log WHERE sandbox_id = %s AND seq > %s ORDER BY seq",
        (sandbox, after),
    ).fetchall()
    envelopes = [_envelope(sandbox, row) for row in rows]
    for envelope in envelopes:
        assert event_errors(envelope) == []
    return envelopes


def event_counter(conn: psycopg.Connection, sandbox: UUID) -> int:
    row = conn.execute(
        "SELECT event_counter FROM sandboxes WHERE sandbox_id = %s", (sandbox,)
    ).fetchone()
    assert row is not None
    conn.commit()
    return int(row[0])
