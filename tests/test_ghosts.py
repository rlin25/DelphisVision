"""``dv_api.ghosts`` (DV-040): creation rules and the competing-group helpers that DV-041 and
DV-042 call. The worker path is covered by scenarios S01 and S09."""

import json
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from drift.contract_tools import event_errors

from dv_api import ghosts
from dv_api.candidates import CandidateSet, ResolvedCandidate
from dv_api.classifier import ClassifierResult
from dv_api.db.migrate import migrate
from dv_api.outbox import _envelope
from dv_api.seed import load_moment, load_seed
from dv_api.worker.process import ClaimedMessage, proposal_from

REPO = Path(__file__).resolve().parent.parent
SEED = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))


@pytest.fixture
def sandbox(conn: psycopg.Connection) -> UUID:
    migrate(conn)
    sandbox_id = load_seed(conn, SEED, now=load_moment({"SEED_CLOCK": "2026-12-02"})).sandbox_id
    conn.commit()
    return sandbox_id


def _message(conn: psycopg.Connection, sandbox: UUID) -> UUID:
    row = conn.execute(
        "INSERT INTO messages (sandbox_id, source, author_id, text, origin, transaction_id)"
        " VALUES (%s, 'sim', 'visitor', 'x', 'external', %s) RETURNING message_id",
        (sandbox, uuid4()),
    ).fetchone()
    assert row is not None
    return row[0]


def _ghost(conn: psycopg.Connection, sandbox: UUID, proposal: ghosts.Proposal) -> str | None:
    return ghosts.create_ghost(
        conn,
        sandbox,
        _message(conn, sandbox),
        proposal,
        ttl_seconds=600,
        transaction_id=uuid4(),
    )


def _events(conn: psycopg.Connection, sandbox: UUID) -> list[tuple[str, str, list[str]]]:
    rows = conn.execute(
        "SELECT seq, type, transaction_id, origin::text, caused_by_visitor, payload, ts"
        " FROM event_log WHERE sandbox_id = %s AND type LIKE 'ghost.%%' ORDER BY seq",
        (sandbox,),
    ).fetchall()
    out = []
    for row in rows:
        envelope = _envelope(sandbox, row)
        assert event_errors(envelope) == []
        p = envelope["payload"]
        out.append((envelope["type"], p["ghost_id"], p["competing_with"]))
    return out


REVISE = ghosts.Proposal("revision", "Launch moved.", 0.8, target_decision_id="D-004")


def test_new_decision_never_competes(conn: psycopg.Connection, sandbox: UUID) -> None:
    new = ghosts.Proposal(
        "new_decision", "Ship it.", 0.9, proposed_title="Ship", proposed_team=None
    )
    a = _ghost(conn, sandbox, new)
    b = _ghost(conn, sandbox, new)
    row = conn.execute(
        "SELECT target_decision_id, base_version, proposed_title, candidate_source"
        " FROM ghosts WHERE ghost_id = %s",
        (a,),
    ).fetchone()
    assert row == (None, None, "Ship", None)
    assert _events(conn, sandbox) == [("ghost.proposed", a, []), ("ghost.proposed", b, [])]


def test_third_ghost_updates_the_whole_group(conn: psycopg.Connection, sandbox: UUID) -> None:
    made = []
    for _ in range(3):  # one transaction each, as in the worker: created_at orders the group
        made.append(_ghost(conn, sandbox, REVISE))
        conn.commit()
    a, b, c = made
    assert _events(conn, sandbox)[-4:] == [
        ("ghost.proposed", c, [a, b]),
        ("ghost.competing", a, [b, c]),
        ("ghost.competing", b, [a, c]),
        ("ghost.competing", c, [a, b]),
    ]


def test_inactive_target_gets_no_ghost(conn: psycopg.Connection, sandbox: UUID) -> None:
    conn.execute(
        "UPDATE decisions SET status = 'withdrawn' WHERE sandbox_id = %s AND decision_id = 'D-004'",
        (sandbox,),
    )
    assert _ghost(conn, sandbox, REVISE) is None
    assert conn.execute("SELECT count(*) FROM ghosts").fetchone() == (0,)
    assert _events(conn, sandbox) == []


def test_group_shrink_emits_empty_competing_with(conn: psycopg.Connection, sandbox: UUID) -> None:
    a = _ghost(conn, sandbox, REVISE)
    b = _ghost(conn, sandbox, REVISE)
    txn = uuid4()
    conn.execute(
        "UPDATE ghosts SET status = 'rejected', resolved_at = now(), resolved_by = 'x'"
        " WHERE ghost_id = %s",
        (a,),
    )
    assert ghosts.emit_group_shrink(conn, sandbox, "D-004", transaction_id=txn, origin="external")
    assert _events(conn, sandbox)[-1] == ("ghost.competing", b, [])
    # nothing left pending: nothing to say
    conn.execute(
        "UPDATE ghosts SET status = 'rejected', resolved_at = now(), resolved_by = 'x'"
        " WHERE ghost_id = %s",
        (b,),
    )
    assert (
        ghosts.emit_group_shrink(conn, sandbox, "D-004", transaction_id=txn, origin="external")
        is None
    )


def _result(**fields: Any) -> ClassifierResult:  # noqa: ANN401
    base: dict[str, Any] = {
        "label": "cancellation",
        "target_decision_id": "D-004",
        "confidence": 0.9,
        "statement": None,
        "title": None,
        "team": None,
        "model": "m",
        "tokens_in": 1,
        "tokens_out": 1,
        "cost_usd": 0,
    }
    return ClassifierResult(**(base | fields))


def test_proposal_from_classifier_result() -> None:
    message = ClaimedMessage(uuid4(), uuid4(), "Kill the launch", uuid4(), "external", "sim", "v")
    found = CandidateSet(
        "recall", (ResolvedCandidate("D-004", "Public launch date", "product", "t", 3, 1),)
    )
    cancel = proposal_from(_result(), message, found)
    assert (cancel.kind, cancel.proposed_text, cancel.target_decision_id) == (
        "cancellation",
        "Withdrawn: Public launch date.",
        "D-004",
    )
    new = proposal_from(
        _result(
            label="new_decision",
            target_decision_id=None,
            statement="Adopt a four-day week.",
            title="Four-day week",
            team="finance",
        ),
        message,
        found,
    )
    assert (new.proposed_title, new.proposed_team, new.target_decision_id) == (
        "Four-day week",
        "finance",
        None,
    )
    assert ghosts.candidate_matches(found) == [
        {"decision_id": "D-004", "rank": 1, "current_version": 3}
    ]
