"""S09 Pending ghost cap (seed/golden-cases.json ``scenario_cases``). Implemented by DV-040.

Steps:
    1. Create 8 pending ghosts
    2. Send a 9th qualifying message

Expect:
    - Message dropped with a reply asking the visitor to review first
    - No ghost, meter not charged
"""

import json
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
from config_values import CONTRACT, ENV

from dv_api.classifier import RecordedModelClient
from dv_api.config import load_config
from dv_api.db.migrate import migrate
from dv_api.memory import InMemoryMemoryLayer
from dv_api.seed import load_moment, load_seed
from dv_api.worker.process import REPLY_PENDING_CAP, WorkerDeps, process_message

REPO = Path(__file__).resolve().parents[2]
SEED = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
CONFIG = load_config(CONTRACT, ENV)
CAP = CONFIG.review.max_pending_ghosts_per_sandbox


def _reply(n: int) -> dict[str, Any]:
    answer = {
        "label": "new_decision",
        "target_decision_id": None,
        "confidence": 0.9,
        "statement": f"Adopt initiative number {n}.",
        "title": f"Initiative {n}",
        "team": "engineering",
    }
    return {"text": json.dumps(answer), "tokens_in": 700, "tokens_out": 30}


def _texts() -> list[str]:
    return [f"We will adopt initiative number {n}" for n in range(1, CAP + 2)]


def _message(conn: psycopg.Connection, sandbox: UUID, text: str) -> UUID:
    row = conn.execute(
        "INSERT INTO messages (sandbox_id, source, author_id, text, origin, transaction_id)"
        " VALUES (%s, 'sim', 'visitor', %s, 'external', %s) RETURNING message_id",
        (sandbox, text, uuid4()),
    ).fetchone()
    assert row is not None
    conn.commit()
    return row[0]


def test_s09_pending_ghost_cap(conn: psycopg.Connection) -> None:
    assert CAP == 8
    migrate(conn)
    sandbox = load_seed(conn, SEED, now=load_moment({"SEED_CLOCK": "2026-12-02"})).sandbox_id
    conn.execute("INSERT INTO sessions (sandbox_id, ip_hash) VALUES (%s, 'test-ip')", (sandbox,))
    conn.commit()
    texts = _texts()
    client = RecordedModelClient(
        {"message_text": t, "reply": _reply(n)} for n, t in enumerate(texts, 1)
    )
    worker = WorkerDeps(config=CONFIG, memory=InMemoryMemoryLayer(), client=client)

    # 1. eight qualifying messages become eight pending ghosts
    for text in texts[:CAP]:
        outcome = process_message(conn, _message(conn, sandbox, text), worker)
        assert outcome.status == "processed" and outcome.ghost_id is not None
    assert conn.execute(
        "SELECT count(*) FROM ghosts WHERE sandbox_id = %s AND status = 'pending'", (sandbox,)
    ).fetchone() == (CAP,)
    counted_before = conn.execute(
        "SELECT messages_counted, spent_usd FROM sessions WHERE sandbox_id = %s", (sandbox,)
    ).fetchone()
    assert counted_before is not None and counted_before[0] == CAP
    events_before = conn.execute(
        "SELECT count(*) FROM event_log WHERE sandbox_id = %s AND type = 'ghost.proposed'",
        (sandbox,),
    ).fetchone()
    assert events_before == (CAP,)

    # 2. the ninth is refused
    ninth = _message(conn, sandbox, texts[CAP])
    outcome = process_message(conn, ninth, worker)

    assert (outcome.status, outcome.reason, outcome.ghost_id) == ("dropped", "pending_cap", None)
    # dropped with the reply asking to review first (the chat picks it from messages.error)
    assert conn.execute(
        "SELECT status::text, label, error, counted_in_meter FROM messages WHERE message_id = %s",
        (ninth,),
    ).fetchone() == ("dropped", "new_decision", "pending_cap", False)
    assert "Review those first" in REPLY_PENDING_CAP
    # no ghost and no ghost event
    assert conn.execute(
        "SELECT count(*) FROM ghosts WHERE sandbox_id = %s", (sandbox,)
    ).fetchone() == (CAP,)
    assert conn.execute(
        "SELECT count(*) FROM ghosts WHERE message_id = %s", (ninth,)
    ).fetchone() == (0,)
    assert conn.execute(
        "SELECT count(*) FROM event_log WHERE sandbox_id = %s AND type LIKE 'ghost.%%'",
        (sandbox,),
    ).fetchone() == (CAP,)
    # meter not charged: the ledger row is uncounted and the session totals did not move
    assert conn.execute(
        "SELECT counted FROM usage_ledger WHERE message_id = %s", (ninth,)
    ).fetchall() == [(False,)]
    assert (
        conn.execute(
            "SELECT messages_counted, spent_usd FROM sessions WHERE sandbox_id = %s", (sandbox,)
        ).fetchone()
        == counted_before
    )
