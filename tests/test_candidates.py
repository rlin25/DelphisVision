"""Candidate retrieval (DV-030), including the retrieval half of scenario S12.

Real Postgres with the real seed; Hindsight is faked at the `MemoryLayer` protocol.
"""

import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
from config_values import CONTRACT, ENV
from drift.contract_tools import event_errors, golden_cases

from dv_api.candidates import CandidateSet, retrieve_candidates
from dv_api.config import CandidatesConfig, load_config
from dv_api.db.migrate import migrate
from dv_api.memory import Candidate, InMemoryMemoryLayer, MemoryLayerError
from dv_api.seed import load_moment, load_seed

REPO = Path(__file__).resolve().parent.parent
SEED = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
CLOCK = load_moment({"SEED_CLOCK": "2026-12-02"})
SETTINGS = load_config(CONTRACT, ENV).classifier.candidates
G02 = next(c["text"] for c in golden_cases()["message_cases"] if c["id"] == "G02")


class StubRecall(InMemoryMemoryLayer):
    """Recall returns a fixed ranking; honors `k`, as every implementation does."""

    def __init__(self, *ids: str) -> None:
        super().__init__()
        self.ids = ids
        self.calls: list[tuple[str, str]] = []
        self.hang: threading.Event | None = None
        self.error: Exception | None = None

    def recall_candidates(self, bank_id: str, *, query: str, k: int = 3) -> list[Candidate]:
        self.calls.append((bank_id, query))
        if self.hang is not None:
            self.hang.wait(10)
        if self.error is not None:
            raise self.error
        self._check()
        return [Candidate(d, None, i) for i, d in enumerate(self.ids[:k], start=1)]


@pytest.fixture
def sandbox(conn: psycopg.Connection) -> Iterator[UUID]:
    migrate(conn)
    sandbox_id = load_seed(conn, SEED, now=CLOCK).sandbox_id
    conn.commit()
    yield sandbox_id


def run(
    conn: psycopg.Connection,
    sandbox: UUID,
    memory: StubRecall,
    settings: CandidatesConfig = SETTINGS,
) -> CandidateSet:
    return retrieve_candidates(
        conn,
        memory,
        sandbox,
        G02,
        transaction_id=uuid4(),
        settings=settings,
    )


def ids(result: CandidateSet) -> list[str]:
    return [c.decision_id for c in result.candidates]


def degraded_states(conn: psycopg.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT payload->>'state' FROM event_log WHERE type = 'system.degraded' ORDER BY seq"
    )
    return [r[0] for r in rows]


def test_recall_order_is_kept_and_current_version_is_resolved(
    conn: psycopg.Connection, sandbox: UUID
) -> None:
    memory = StubRecall("D-014", "D-004", "D-008")
    result = run(conn, sandbox, memory)

    assert result.source == "recall"
    assert [(c.decision_id, c.rank) for c in result.candidates] == [
        ("D-014", 1),
        ("D-004", 2),
        ("D-008", 3),
    ]
    launch = result.candidates[1]
    assert (launch.title, launch.team, launch.current_version, launch.text) == (
        "Public launch date",
        "product",
        3,
        "Public launch moved to February 24.",
    )
    assert memory.calls == [("dv-seed", G02)]
    assert degraded_states(conn) == []


def test_inactive_and_unknown_ids_do_not_use_up_the_k_slots(
    conn: psycopg.Connection, sandbox: UUID
) -> None:
    # D-003 is superseded, D-015 withdrawn, D-999 does not exist.
    result = run(
        conn, sandbox, StubRecall("D-003", "D-015", "D-999", "D-004", "D-021", "D-020", "D-001")
    )
    assert result.source == "recall"
    assert [(c.decision_id, c.rank) for c in result.candidates] == [
        ("D-004", 1),
        ("D-021", 2),
        ("D-020", 3),
    ]


@pytest.mark.parametrize("recalled", [(), ("D-003", "D-015", "D-999")])
def test_recall_that_resolves_nothing_falls_back_without_a_degraded_badge(
    conn: psycopg.Connection, sandbox: UUID, recalled: tuple[str, ...]
) -> None:
    result = run(conn, sandbox, StubRecall(*recalled))
    assert result.source == "all_active"
    assert len(result.candidates) == 23
    assert not {"D-003", "D-015"} & set(ids(result))
    assert [c.rank for c in result.candidates] == list(range(1, 24))
    assert degraded_states(conn) == []


@pytest.mark.parametrize(
    ("error", "state"),
    [
        (MemoryLayerError("unreachable"), "down"),
        (MemoryLayerError("rejected"), "down"),
        (MemoryLayerError("timeout"), "slow"),
        (ValueError("unexpected response shape"), "down"),
    ],
)
def test_s12_recall_failure_falls_back_to_all_active_and_emits_degraded(
    conn: psycopg.Connection, sandbox: UUID, error: Exception, state: str
) -> None:
    memory = StubRecall("D-004")
    memory.error = error
    txn = uuid4()
    result = retrieve_candidates(conn, memory, sandbox, G02, transaction_id=txn, settings=SETTINGS)

    assert result.source == "all_active"
    assert "D-004" in ids(result)  # G02's expected target, so a ghost can still be proposed
    assert len(result.candidates) == 23

    row = conn.execute(
        "SELECT type, seq, origin::text, transaction_id, ts, payload FROM event_log"
    ).fetchone()
    assert row is not None
    assert row[3] == txn
    assert row[5] == {"component": "memory_layer", "state": state}
    envelope = {
        "event_id": f"{row[1]}-0",
        "sandbox_id": str(sandbox),
        "type": row[0],
        "version_counter": row[1],
        "origin": row[2],
        "transaction_id": str(row[3]),
        "ts": row[4].isoformat(),
        "payload": row[5],
    }
    assert event_errors(envelope) == []


def test_slow_recall_is_abandoned_at_the_deadline(conn: psycopg.Connection, sandbox: UUID) -> None:
    memory = StubRecall("D-004")
    memory.hang = threading.Event()
    started = time.monotonic()
    try:
        settings = SETTINGS.model_copy(update={"recall_timeout_seconds": 0.2})
        result = run(conn, sandbox, memory, settings)
        elapsed = time.monotonic() - started
    finally:
        memory.hang.set()
    assert elapsed < 3  # the hung call would take 10 s
    assert result.source == "all_active"
    assert degraded_states(conn) == ["slow"]


def test_no_transaction_is_open_while_recall_runs(conn: psycopg.Connection, sandbox: UUID) -> None:
    seen: list[psycopg.pq.TransactionStatus] = []

    class Probe(StubRecall):
        def recall_candidates(self, bank_id: str, *, query: str, k: int = 3) -> list[Candidate]:
            seen.append(conn.info.transaction_status)
            return super().recall_candidates(bank_id, query=query, k=k)

    run(conn, sandbox, Probe("D-004"))
    assert seen == [psycopg.pq.TransactionStatus.IDLE]
    assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE


def test_an_open_transaction_is_refused_before_recall_or_any_write(
    conn: psycopg.Connection, sandbox: UUID
) -> None:
    # On a non-autocommit connection any earlier statement, even a read, leaves one open.
    conn.execute("SELECT 1")
    memory = StubRecall("D-004")
    memory.fail = "unreachable"
    with pytest.raises(RuntimeError, match="open transaction"):
        run(conn, sandbox, memory)
    assert memory.calls == []
    assert degraded_states(conn) == []

    conn.rollback()
    assert run(conn, sandbox, memory).source == "all_active"


def test_degraded_is_emitted_on_state_changes_only_and_clears_on_recovery(
    conn: psycopg.Connection, sandbox: UUID
) -> None:
    memory = StubRecall("D-004")
    for kind in ("unreachable", "unreachable", "timeout", None, None, "unreachable"):
        memory.fail = kind
        run(conn, sandbox, memory)
    assert degraded_states(conn) == ["down", "slow", "ok", "down"]


def test_all_active_mode_skips_recall(conn: psycopg.Connection, sandbox: UUID) -> None:
    memory = StubRecall("D-004")
    result = run(conn, sandbox, memory, SETTINGS.model_copy(update={"mode": "all_active"}))
    assert result.source == "all_active"
    assert len(result.candidates) == 23
    assert memory.calls == []


def test_all_active_is_capped_keeping_the_most_recently_changed(
    conn: psycopg.Connection, sandbox: UUID
) -> None:
    conn.execute("UPDATE decisions SET updated_at = now() WHERE decision_id = 'D-001'")
    conn.commit()
    settings = SETTINGS.model_copy(update={"mode": "all_active", "max_all_active": 2})
    result = run(conn, sandbox, StubRecall(), settings)
    assert len(result.candidates) == 2
    assert result.candidates[0].decision_id == "D-001"


def test_candidates_come_only_from_the_given_sandbox(
    conn: psycopg.Connection, sandbox: UUID
) -> None:
    row = conn.execute(
        "INSERT INTO sandboxes (kind, state, bank_id) VALUES ('synthetic', 'ready', 'dv-other')"
        " RETURNING sandbox_id"
    ).fetchone()
    conn.commit()
    assert row is not None
    memory = StubRecall("D-004")
    result = run(conn, row[0], memory)
    assert result.candidates == ()
    assert memory.calls == [("dv-other", G02)]


def test_unknown_sandbox_is_an_error(conn: psycopg.Connection, sandbox: UUID) -> None:
    with pytest.raises(LookupError):
        run(conn, uuid4(), StubRecall("D-004"))
