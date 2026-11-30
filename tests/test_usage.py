"""The usage ledger writer, the meter estimate and drill C7 (DV-071).

``record_usage`` is the one writer of ``usage_ledger``; these tests pin its counting rules against
``config.yaml`` (``budget.count_failed_attempts``, ``monitoring.counted_in_budget``) and its
``usage.updated`` events. ``test_c7_global_daily_cap`` is drill C7 (ACCEPTANCE.md Script C).
"""

import re
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from budget_harness import (
    CALL_COST,
    V1,
    FixedModel,
    budget_config,
    message,
    new_visitor,
    prepared_db,
    process,
    running_app,
)
from config_values import CONTRACT, ENV

from dv_api.config import Config, load_config
from dv_api.db.migrate import migrate
from dv_api.usage import (
    LEDGER_KINDS,
    RETAIN_ESTIMATE_TOKENS_IN,
    RETAIN_ESTIMATE_TOKENS_OUT,
    price_tokens,
    record_retain_estimate,
    record_usage,
    release_message_usage,
    seconds_until_utc_midnight,
    usage_from_spend,
)

REPO = Path(__file__).resolve().parents[1]
CONFIG = load_config(CONTRACT, ENV)
MODEL = ENV["CLASSIFIER_MODEL"]


def test_ledger_kinds_match_the_schema() -> None:
    schema = (REPO / "contracts" / "schema.sql").read_text(encoding="utf-8")
    check = re.search(r"kind\s+text NOT NULL CHECK \(kind IN \(([^)]*)\)\)", schema)
    assert check is not None
    assert {k.strip().strip("'") for k in check.group(1).split(",")} == LEDGER_KINDS


# ---------------------------------------------------------------- record_usage


def _sandbox(conn: psycopg.Connection, kind: str, with_session: bool) -> uuid.UUID:
    row = conn.execute(
        "INSERT INTO sandboxes (kind, state, bank_id, expires_at)"
        " VALUES (%s, 'ready', %s, now() + interval '1 hour') RETURNING sandbox_id",
        (kind, f"dv-{uuid.uuid4()}"),
    ).fetchone()
    assert row is not None
    if with_session:
        conn.execute("INSERT INTO sessions (sandbox_id, ip_hash) VALUES (%s, 'h')", (row[0],))
    return row[0]


def _message(conn: psycopg.Connection, sandbox_id: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    txn = uuid.uuid4()
    row = conn.execute(
        "INSERT INTO messages (sandbox_id, source, author_id, text, origin, transaction_id)"
        " VALUES (%s, 'sim', 'visitor', 'hi', 'external', %s) RETURNING message_id",
        (sandbox_id, txn),
    ).fetchone()
    assert row is not None
    return row[0], txn


def _events(conn: psycopg.Connection, sandbox_id: uuid.UUID) -> list[tuple]:
    return conn.execute(
        "SELECT type, transaction_id, origin::text, payload FROM event_log"
        " WHERE sandbox_id = %s ORDER BY seq",
        (sandbox_id,),
    ).fetchall()


@pytest.fixture
def ledger_db(conn: psycopg.Connection) -> psycopg.Connection:
    migrate(conn)
    conn.commit()
    return conn


def test_counted_row_moves_the_meter_and_emits_usage_updated(
    ledger_db: psycopg.Connection,
) -> None:
    conn = ledger_db
    sandbox = _sandbox(conn, "visitor", with_session=True)
    message_id, txn = _message(conn, sandbox)
    entry = record_usage(
        conn,
        CONFIG,
        kind="classify",
        sandbox_id=sandbox,
        message_id=message_id,
        model=MODEL,
        tokens_in=800,
        tokens_out=40,
    )
    assert (entry.cost_usd, entry.counted) == (CALL_COST, True)
    assert entry.usage is not None and entry.usage.used_usd == pytest.approx(0.0001)
    assert entry.usage.messages_remaining_estimate == 1499  # (0.15 - 0.0001) / 0.0001
    assert _events(conn, sandbox) == [
        ("usage.updated", txn, "system", {"used": 0.0001, "limit": 0.15, "state": "ok"})
    ]
    row = conn.execute("SELECT spent_usd, messages_counted FROM sessions").fetchone()
    assert row == (CALL_COST, 1)


@pytest.mark.parametrize("count_failed", [False, True])
def test_failed_attempts_follow_count_failed_attempts(
    ledger_db: psycopg.Connection, count_failed: bool
) -> None:
    conn = ledger_db
    config = budget_config(count_failed_attempts=count_failed)
    sandbox = _sandbox(conn, "visitor", with_session=True)
    entry = record_usage(
        conn, config, kind="adversary", sandbox_id=sandbox, cost_usd=Decimal("0.01"), failed=True
    )
    assert entry.counted is count_failed
    assert len(_events(conn, sandbox)) == (1 if count_failed else 0)


@pytest.mark.parametrize("counted_in_budget", [False, True])
def test_synthetic_checks_follow_monitoring_counted_in_budget(
    ledger_db: psycopg.Connection, counted_in_budget: bool
) -> None:
    conn = ledger_db
    monitoring = CONFIG.monitoring.model_copy(update={"counted_in_budget": counted_in_budget})
    config = CONFIG.model_copy(update={"monitoring": monitoring})
    hidden = _sandbox(conn, "synthetic", with_session=False)
    by_kind = record_usage(
        conn, config, kind="synthetic", sandbox_id=None, model=MODEL, tokens_in=9
    )
    by_sandbox = record_usage(conn, config, kind="classify", sandbox_id=hidden, model=MODEL)
    assert (by_kind.counted, by_sandbox.counted) == (counted_in_budget, counted_in_budget)
    assert by_sandbox.usage is None and by_sandbox.event_seq is None


def test_owner_sandbox_counts_toward_the_daily_cap_without_a_meter(
    ledger_db: psycopg.Connection,
) -> None:
    conn = ledger_db
    slack = _sandbox(conn, "slack", with_session=False)
    entry = record_usage(conn, CONFIG, kind="classify", sandbox_id=slack, cost_usd=Decimal("1"))
    assert (entry.counted, entry.session_id, entry.usage) == (True, None, None)
    assert _events(conn, slack) == []
    assert conn.execute("SELECT sum(spent_usd) FROM daily_spend").fetchone() == (Decimal(1),)


def test_unknown_kind_is_refused(ledger_db: psycopg.Connection) -> None:
    with pytest.raises(ValueError, match="unknown usage_ledger kind"):
        record_usage(ledger_db, CONFIG, kind="recall", sandbox_id=None)  # type: ignore[arg-type]


def test_retain_is_charged_at_the_spike_estimate(ledger_db: psycopg.Connection) -> None:
    conn = ledger_db
    sandbox = _sandbox(conn, "visitor", with_session=True)
    entry = record_retain_estimate(conn, CONFIG, sandbox_id=sandbox)
    # 2,650 in and 335 out at 0.10 and 0.50 per million tokens.
    assert entry.cost_usd == Decimal("0.000433")
    assert conn.execute("SELECT kind, tokens_in, tokens_out FROM usage_ledger").fetchone() == (
        "hindsight_retain",
        RETAIN_ESTIMATE_TOKENS_IN,
        RETAIN_ESTIMATE_TOKENS_OUT,
    )
    assert entry.cost_usd == price_tokens(CONFIG.llm, MODEL, 2650, 335)


def test_release_un_counts_a_message(ledger_db: psycopg.Connection) -> None:
    conn = ledger_db
    sandbox = _sandbox(conn, "visitor", with_session=True)
    message_id, _ = _message(conn, sandbox)
    record_usage(
        conn,
        CONFIG,
        kind="classify",
        sandbox_id=sandbox,
        message_id=message_id,
        cost_usd=Decimal("0.13"),
    )
    released = release_message_usage(conn, CONFIG, message_id=message_id)
    assert released is not None and released.usage is not None
    assert (released.cost_usd, released.usage.used_usd) == (Decimal("0.13"), 0.0)
    states = [e[3]["state"] for e in _events(conn, sandbox)]
    assert states == ["near_cap", "ok"]
    assert conn.execute("SELECT spent_usd, messages_counted FROM sessions").fetchone() == (0, 0)
    assert release_message_usage(conn, CONFIG, message_id=message_id) is None


def test_remaining_estimate() -> None:
    budget = CONFIG.budget
    zero = Decimal(0)
    assert usage_from_spend(zero, zero, budget).messages_remaining_estimate is None
    # 0.03 over 3 messages: 0.01 each, 0.12 left in the session.
    assert usage_from_spend(Decimal("0.03"), zero, budget, 3).messages_remaining_estimate == 12
    # Today's remaining global spend is the tighter bound.
    tight = usage_from_spend(Decimal("0.03"), Decimal("4.98"), budget, 3)
    assert tight.messages_remaining_estimate == 2
    full = usage_from_spend(Decimal("0.01"), Decimal("5"), budget, 1)
    assert (full.global_state, full.messages_remaining_estimate) == ("at_capacity", 0)


def test_cap_resets_at_utc_midnight() -> None:
    assert seconds_until_utc_midnight(datetime(2026, 12, 2, 23, 59, 30, tzinfo=UTC)) == 30
    assert seconds_until_utc_midnight(datetime(2026, 12, 2, 0, 0, tzinfo=UTC)) == 86400


# ---------------------------------------------------------------- drill C7


@pytest.fixture
def db(
    db_url: str, monkeypatch: pytest.MonkeyPatch, config_env: None
) -> Iterator[psycopg.Connection]:
    yield from prepared_db(db_url, monkeypatch)


def test_c7_global_daily_cap(db_url: str, db: psycopg.Connection) -> None:
    """C7: set the global daily cap to a tiny value. New messages get "demo is at capacity";
    viewing and reviewing still work."""
    config: Config = budget_config(global_daily_usd=float(CALL_COST))
    model = FixedModel()
    with running_app(config) as client:
        first = new_visitor(client)
        assert first["usage"]["global_state"] == "ok"
        sent = client.post(f"{V1}/messages", json=message())
        assert sent.status_code == 202
        process(db_url, config, model, sent.json()["message_id"])  # today's spend reaches the cap

        # The same visitor is far from their own limit, but the demo is at capacity.
        usage = client.get(f"{V1}/usage").json()
        assert (usage["state"], usage["global_state"]) == ("ok", "at_capacity")
        refused = client.post(f"{V1}/messages", json=message())
        assert refused.status_code == 429
        body = refused.json()
        assert body["code"] == "at_capacity"
        assert "demo is at capacity" in body["message"]
        assert 0 < body["retry_after_seconds"] <= 86400

        # A new visitor still gets a sandbox and can look around, but cannot send.
        second = new_visitor(client)
        assert second["usage"]["global_state"] == "at_capacity"
        assert second["demo_state"] == "live"
        assert client.get(f"{V1}/graph").status_code == 200
        assert client.get(f"{V1}/decisions/D-004").status_code == 200
        assert client.get(f"{V1}/usage").json()["global_state"] == "at_capacity"
        again = client.post(f"{V1}/messages", json=message())
        assert (again.status_code, again.json()["code"]) == (429, "at_capacity")

        # Nothing refused was stored, queued or charged.
        assert db.execute("SELECT count(*) FROM messages").fetchone() == (1,)
        assert len(model.requests) == 1
        assert db.execute("SELECT count(*) FROM usage_ledger").fetchone() == (1,)
