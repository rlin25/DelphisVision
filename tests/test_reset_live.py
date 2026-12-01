"""``make reset-live`` (DV-083): one command restores the Slack owner sandbox to the seed state.

Real Postgres and Redis; Hindsight is the in-memory fake at the ``MemoryLayer`` protocol.
"""

import json
import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest
import redis
from config_values import CONTRACT, ENV
from drift.contract_tools import event_errors

from dv_api import outbox, reset_live, slack
from dv_api.config import Config, load_config
from dv_api.db.migrate import migrate
from dv_api.memory import BankConfig, DecisionVersionText, InMemoryMemoryLayer
from dv_api.seed import load_moment, load_seed

REPO = Path(__file__).resolve().parents[1]
SEED = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
OWNER_BANK = "dv-slack-live"
GRAPH = {
    "people": "person_id, name, role, team",
    "decisions": "decision_id, title, team, owner_id, status, current_version",
    "decision_versions": "decision_id, version, kind, text, author_id, source_quote, created_at",
    "decision_people": "decision_id, person_id, involvement",
    "decision_edges": "from_decision, to_decision, kind",
    "decision_evidence": "decision_id, version, status, quotes",
}
ACTIVITY = ("review_actions", "ghosts", "messages", "event_log")


def _version(decision_id: str, version: int, text: str) -> DecisionVersionText:
    return DecisionVersionText(
        decision_id, version, text, "product", "P-01", "seed", datetime(2026, 12, 2, tzinfo=UTC)
    )


@pytest.fixture
def config() -> Config:
    return load_config(CONTRACT, ENV)


@pytest.fixture
def db(db_url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(db_url, autocommit=True) as c:
        migrate(c)
        load_seed(c, SEED, now=load_moment({"SEED_CLOCK": "2026-12-02"}))
        yield c


@pytest.fixture
def r() -> Iterator[redis.Redis]:
    url = os.environ.get("REDIS_URL")
    if not url:
        pytest.skip("REDIS_URL not set; run `make test` for Redis tests")
    client = redis.Redis.from_url(url)
    yield client
    keys = list(client.scan_iter("sbx:*:events"))
    if keys:
        client.delete(*keys)
    client.close()


@pytest.fixture
def memory() -> InMemoryMemoryLayer:
    m = InMemoryMemoryLayer()
    m.create_bank("dv-seed", BankConfig())
    m.retain_version("dv-seed", _version("D-004", 3, "Public launch is on January 20."))
    return m


def _graph(conn: psycopg.Connection, bank_id: str) -> dict[str, list[tuple[Any, ...]]]:
    sbx = conn.execute("SELECT sandbox_id FROM sandboxes WHERE bank_id = %s", (bank_id,)).fetchone()
    assert sbx is not None
    return {
        table: conn.execute(
            f"SELECT {cols} FROM {table} WHERE sandbox_id = %s ORDER BY {cols}", (sbx[0],)
        ).fetchall()
        for table, cols in GRAPH.items()
    }


def _count(conn: psycopg.Connection, table: str, sandbox_id: uuid.UUID) -> int:
    row = conn.execute(f"SELECT count(*) FROM {table} WHERE sandbox_id = %s", (sandbox_id,))
    return int(row.fetchone()[0])  # type: ignore[index]


def _stream(r: redis.Redis, sandbox_id: uuid.UUID) -> list[tuple[str, dict[str, Any]]]:
    return [
        (entry_id.decode(), json.loads(fields[b"data"]))
        for entry_id, fields in r.xrange(outbox.stream_key(sandbox_id))
    ]


def _play_the_demo(conn: psycopg.Connection, r: redis.Redis, sandbox_id: uuid.UUID) -> int:
    """What a Script B rehearsal leaves behind. Returns the newest event seq."""
    with conn.transaction():
        message_id = conn.execute(
            "INSERT INTO messages (sandbox_id, source, author_id, text, origin, transaction_id,"
            " slack_ts) VALUES (%s, 'slack', 'U1', 'push the launch back a month', 'external',"
            " %s, '1700000000.000100') RETURNING message_id",
            (sandbox_id, uuid.uuid4()),
        ).fetchone()[0]  # type: ignore[index]
        conn.execute(
            "INSERT INTO ghosts (ghost_id, sandbox_id, kind, target_decision_id, base_version,"
            " message_id, proposed_text, confidence, expires_at, status, resolved_at)"
            " VALUES ('gh_aaaaaaaaaaaa', %s, 'revision', 'D-004', 3, %s, 'Launch moves.', 0.9,"
            " now() + interval '1 hour', 'approved', now())",
            (sandbox_id, message_id),
        )
        conn.execute(
            "INSERT INTO review_actions (sandbox_id, ghost_id, transaction_id, action, actor_id,"
            " origin, result) VALUES (%s, 'gh_aaaaaaaaaaaa', %s, 'approve', 'U1', 'external',"
            " 'applied')",
            (sandbox_id, uuid.uuid4()),
        )
        conn.execute(
            "INSERT INTO decision_versions (sandbox_id, decision_id, version, kind, text)"
            " VALUES (%s, 'D-004', 4, 'revised', 'Public launch moves a month.')",
            (sandbox_id,),
        )
        conn.execute(
            "UPDATE decisions SET current_version = 4 WHERE sandbox_id = %s"
            " AND decision_id = 'D-004'",
            (sandbox_id,),
        )
        conn.execute(
            "UPDATE decisions SET status = 'withdrawn' WHERE sandbox_id = %s"
            " AND decision_id = 'D-012'",
            (sandbox_id,),
        )
        conn.execute(
            "INSERT INTO usage_ledger (sandbox_id, message_id, kind, cost_usd)"
            " VALUES (%s, %s, 'classify', 0.001)",
            (sandbox_id, message_id),
        )
        for _ in range(3):
            seq = outbox.write_event(
                conn,
                sandbox_id,
                "ghost.proposed",
                transaction_id=uuid.uuid4(),
                origin="external",
                payload={},
            )
    outbox.publish_sandbox(conn, r, sandbox_id)
    # One more that was committed but never published.
    with conn.transaction():
        seq = outbox.write_event(
            conn,
            sandbox_id,
            "ghost.expired",
            transaction_id=uuid.uuid4(),
            origin="system",
            payload={},
        )
    return seq


def test_first_run_creates_the_owner_sandbox_from_the_seed(
    db: psycopg.Connection, r: redis.Redis, memory: InMemoryMemoryLayer, config: Config
) -> None:
    result = reset_live.reset_live(db, r, memory, config)

    assert result.created and result.decisions == 25 and result.published
    row = db.execute(
        "SELECT kind::text, state::text, expires_at, decision_seq FROM sandboxes"
        " WHERE sandbox_id = %s",
        (result.sandbox_id,),
    ).fetchone()
    seed_seq = db.execute("SELECT decision_seq FROM sandboxes WHERE kind = 'seed'").fetchone()
    assert row == ("slack", "ready", None, seed_seq[0])  # type: ignore[index]
    assert slack.owner_bank_id(config) == OWNER_BANK
    assert slack.owner_sandbox_id(db, config) == result.sandbox_id
    assert _graph(db, OWNER_BANK) == _graph(db, "dv-seed")
    assert set(memory.banks) == {"dv-seed", OWNER_BANK}
    assert set(memory.banks[OWNER_BANK].observations) == {"D-004"}


def test_reset_after_a_rehearsal_restores_the_seed_state(
    db: psycopg.Connection, r: redis.Redis, memory: InMemoryMemoryLayer, config: Config
) -> None:
    first = reset_live.reset_live(db, r, memory, config)
    sbx = first.sandbox_id
    last_seq = _play_the_demo(db, r, sbx)
    memory.retain_version(OWNER_BANK, _version("D-004", 4, "Public launch moves a month."))
    memory.retain_version(OWNER_BANK, _version("D-099", 1, "A new decision from Slack."))
    assert _graph(db, OWNER_BANK) != _graph(db, "dv-seed")

    result = reset_live.reset_live(db, r, memory, config)

    assert (result.sandbox_id, result.created, result.decisions) == (sbx, False, 25)
    assert _graph(db, OWNER_BANK) == _graph(db, "dv-seed")
    assert {t: _count(db, t, sbx) for t in ACTIVITY} == {
        "review_actions": 0,
        "ghosts": 0,
        "messages": 0,
        "event_log": 1,
    }
    # Spend already made stays on the ledger; only its link to the deleted message goes.
    assert db.execute("SELECT sandbox_id, message_id FROM usage_ledger").fetchall() == [(sbx, None)]
    # The bank is a fresh clone of the seed bank: the rehearsal's retains are gone.
    bank = memory.banks[OWNER_BANK]
    assert set(bank.observations) == {"D-004"}
    assert [v.version for v in bank.observations["D-004"].versions] == [3]

    # The stream holds only the resync, above every seq a viewer could hold.
    assert result.resync_seq == last_seq + 1
    [(entry_id, envelope)] = _stream(r, sbx)
    assert entry_id == f"{result.resync_seq}-0"
    assert envelope["type"] == "system.resync"
    assert envelope["payload"] == {"reason": "sandbox_reprovisioned"}
    assert envelope["origin"] == "system"
    assert event_errors(envelope) == []


def test_an_open_viewer_reads_the_resync_next(
    db: psycopg.Connection, r: redis.Redis, memory: InMemoryMemoryLayer, config: Config
) -> None:
    """A /live viewer blocked on XREAD at its last seq gets the resync as its next entry."""
    sbx = reset_live.reset_live(db, r, memory, config).sandbox_id
    _play_the_demo(db, r, sbx)
    outbox.publish_sandbox(db, r, sbx)
    viewer_cursor = _stream(r, sbx)[-1][0]

    reset_live.reset_live(db, r, memory, config)

    reply = r.xread({outbox.stream_key(sbx): viewer_cursor}, count=10)
    [(_, entries)] = reply
    assert [json.loads(f[b"data"])["type"] for _, f in entries] == ["system.resync"]


def test_slack_ingest_is_paused_while_resetting(
    db: psycopg.Connection, r: redis.Redis, memory: InMemoryMemoryLayer, config: Config
) -> None:
    sbx = reset_live.reset_live(db, r, memory, config).sandbox_id
    states: list[str] = []

    class Watching(InMemoryMemoryLayer):
        def clone_bank(self, source_bank_id: str, target_bank_id: str) -> None:
            states.append(
                db.execute(
                    "SELECT state::text FROM sandboxes WHERE sandbox_id = %s", (sbx,)
                ).fetchone()[0]  # type: ignore[index]
            )
            memory.clone_bank(source_bank_id, target_bank_id)

    watching = Watching()
    watching.delete_bank = memory.delete_bank  # type: ignore[method-assign]
    reset_live.reset_live(db, r, watching, config)
    assert states == ["provisioning"]


def test_without_a_seed_sandbox_it_fails_and_leaves_it_out_of_service(
    db: psycopg.Connection, r: redis.Redis, memory: InMemoryMemoryLayer, config: Config
) -> None:
    sbx = reset_live.reset_live(db, r, memory, config).sandbox_id
    db.execute("UPDATE sandboxes SET state = 'expiring' WHERE kind = 'seed'")

    with pytest.raises(LookupError, match="seed loader"):
        reset_live.reset_live(db, r, memory, config)

    state = db.execute("SELECT state::text FROM sandboxes WHERE sandbox_id = %s", (sbx,))
    assert state.fetchone() == ("provisioning",)
    assert slack.owner_sandbox_id(db, config) is None  # Slack ingest drops, not feeds, it
    # The failed copy rolled back: the old rows are still there for the next run to replace.
    assert _count(db, "decisions", sbx) == 25

    db.execute("UPDATE sandboxes SET state = 'ready' WHERE kind = 'seed'")
    assert reset_live.reset_live(db, r, memory, config).decisions == 25


def test_refuses_a_bank_held_by_another_kind_of_sandbox(
    db: psycopg.Connection, r: redis.Redis, memory: InMemoryMemoryLayer, config: Config
) -> None:
    db.execute(
        "INSERT INTO sandboxes (kind, state, bank_id) VALUES ('synthetic', 'ready', %s)",
        (OWNER_BANK,),
    )
    with pytest.raises(RuntimeError, match="not kind 'slack'"):
        reset_live.reset_live(db, r, memory, config)
    assert OWNER_BANK not in memory.banks


def test_main_is_the_one_command(
    db: psycopg.Connection,
    db_url: str,
    r: redis.Redis,
    memory: InMemoryMemoryLayer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name, value in {**ENV, "DV_CONFIG_PATH": str(CONTRACT), "DATABASE_URL": db_url}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(reset_live, "memory_from_config", lambda _: memory)

    reset_live.main()
    reset_live.main()

    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith(f"created {OWNER_BANK} (sandbox ")
    assert out[1].startswith(f"reset {OWNER_BANK} (sandbox ")
    assert "25 decisions from the seed" in out[1] and out[1].endswith("published")
    assert _graph(db, OWNER_BANK) == _graph(db, "dv-seed")
