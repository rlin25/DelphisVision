"""``GET /v1/graph``, ``/v1/decisions/{id}``, ``/v1/usage`` and ``/v1/health`` (DV-025).

The real app against the real Postgres and Redis; Hindsight is the in-memory fake. Every response
goes through ``ContractClient``, which fails the test when it diverges from
``contracts/openapi.yaml``.
"""

import json
import time
import uuid
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from config_values import CONTRACT, ENV
from drift.contract_tools import ContractClient

from dv_api import health
from dv_api.config import load_config
from dv_api.db.migrate import migrate
from dv_api.main import app
from dv_api.memory import BankConfig, InMemoryMemoryLayer, metrics
from dv_api.outbox import redis_client
from dv_api.seed import load_moment, load_seed
from dv_api.usage import usage_from_spend

REPO = Path(__file__).resolve().parents[1]
SEED = json.loads((REPO / "seed" / "seed.json").read_text(encoding="utf-8"))
V1 = "/delphisvision/api/v1"


@pytest.fixture
def db(db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[psycopg.Connection]:
    monkeypatch.setenv("DATABASE_URL", db_url)
    with psycopg.connect(db_url, autocommit=True) as c:
        migrate(c)
        load_seed(c, SEED, now=load_moment({"SEED_CLOCK": "2026-12-02"}))
        yield c


@pytest.fixture
def memory() -> InMemoryMemoryLayer:
    memory = InMemoryMemoryLayer()
    memory.create_bank("dv-seed", BankConfig())
    return memory


@pytest.fixture
def client(
    db: psycopg.Connection, config_env: None, memory: InMemoryMemoryLayer
) -> Iterator[ContractClient]:
    with ContractClient(app, base_url="https://app.test") as c:
        app.state.memory = memory
        yield c


@pytest.fixture
def visitor(client: ContractClient, db: psycopg.Connection) -> tuple[uuid.UUID, uuid.UUID]:
    """(session_id, sandbox_id) of a visitor whose cookie is now in ``client``."""
    assert client.post(f"{V1}/session").status_code == 200
    session_id = uuid.UUID(client.cookies["dv_session"])
    row = db.execute("SELECT sandbox_id FROM sessions WHERE session_id = %s", (session_id,))
    return session_id, row.fetchone()[0]  # type: ignore[index]


def _message(db: psycopg.Connection, sandbox_id: uuid.UUID, status: str = "processed") -> uuid.UUID:
    row = db.execute(
        "INSERT INTO messages (sandbox_id, source, author_id, text, origin, transaction_id, status)"
        " VALUES (%s, 'sim', 'visitor', 'push the launch', 'external', %s, %s)"
        " RETURNING message_id",
        (sandbox_id, uuid.uuid4(), status),
    ).fetchone()
    assert row is not None
    return row[0]


def _ghost(db: psycopg.Connection, sandbox_id: uuid.UUID, ghost_id: str, **extra: object) -> None:
    row = {
        "kind": "revision",
        "target_decision_id": "D-004",
        "base_version": 3,
        "proposed_text": "Public launch moved a month later.",
        "confidence": 0.82,
        "candidate_source": "recall",
        "candidate_matches": json.dumps([{"decision_id": "D-004", "rank": 1}]),
        **extra,
    }
    cols = ", ".join(row)
    db.execute(
        f"INSERT INTO ghosts (ghost_id, sandbox_id, message_id, expires_at, {cols})"
        f" VALUES (%s, %s, %s, now() + interval '10 minutes', {', '.join(['%s'] * len(row))})",
        (ghost_id, sandbox_id, _message(db, sandbox_id), *row.values()),
    )


# ---------------------------------------------------------------- no session


@pytest.mark.parametrize("path", ["/graph", "/usage", "/decisions/D-004"])
@pytest.mark.parametrize("cookie", [None, "not-a-uuid", str(uuid.uuid4())])
def test_reads_without_an_active_session_are_404(
    client: ContractClient, path: str, cookie: str | None
) -> None:
    if cookie is not None:
        client.cookies.set("dv_session", cookie)
    response = client.get(f"{V1}{path}")
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


def test_reads_after_the_sandbox_expired_are_404(
    client: ContractClient, db: psycopg.Connection, visitor: tuple[uuid.UUID, uuid.UUID]
) -> None:
    db.execute("UPDATE sandboxes SET expires_at = now() - interval '1 second'")
    for path in ("/graph", "/usage", "/decisions/D-004"):
        assert client.get(f"{V1}{path}").status_code == 404


# ---------------------------------------------------------------- /graph


def test_graph_is_the_visitors_whole_sandbox(
    client: ContractClient, db: psycopg.Connection, visitor: tuple[uuid.UUID, uuid.UUID]
) -> None:
    _, sandbox_id = visitor
    body = client.get(f"{V1}/graph").json()

    def count(table: str) -> int:
        q = f"SELECT count(*) FROM {table} WHERE sandbox_id = %s"  # noqa: S608
        return db.execute(q, (sandbox_id,)).fetchone()[0]  # type: ignore[index]

    assert len(body["decisions"]) == count("decisions") == len(SEED["decisions"])
    assert len(body["versions"]) == count("decision_versions")
    assert len(body["edges"]) == count("decision_edges") == len(SEED["edges"])
    assert body["ghosts"] == []
    assert body["last_event_id"] == "0-0"
    d004 = [v for v in body["versions"] if v["decision_id"] == "D-004"]
    assert [v["version"] for v in d004] == [1, 2, 3]
    assert "January 20" in d004[0]["text"]  # seed dates rendered at SEED_CLOCK
    assert {"from": "D-008", "to": "D-004", "kind": "relates"} in body["edges"]


def test_graph_shows_pending_ghosts_with_rivals_and_resumes_at_the_counter(
    client: ContractClient, db: psycopg.Connection, visitor: tuple[uuid.UUID, uuid.UUID]
) -> None:
    _, sandbox_id = visitor
    _ghost(db, sandbox_id, "gh_aaaaaaaaaaaa")
    _ghost(db, sandbox_id, "gh_bbbbbbbbbbbb", candidate_source=None, candidate_matches=None)
    _ghost(
        db,
        sandbox_id,
        "gh_cccccccccccc",
        kind="new_decision",
        target_decision_id=None,
        base_version=None,
        proposed_title="Hire a designer",
        proposed_team="product",
    )
    _ghost(db, sandbox_id, "gh_dddddddddddd", status="rejected", resolved_at="2026-12-02")
    db.execute("UPDATE sandboxes SET event_counter = 7 WHERE sandbox_id = %s", (sandbox_id,))

    body = client.get(f"{V1}/graph").json()
    ghosts = {g["ghost_id"]: g for g in body["ghosts"]}
    assert set(ghosts) == {"gh_aaaaaaaaaaaa", "gh_bbbbbbbbbbbb", "gh_cccccccccccc"}
    assert ghosts["gh_aaaaaaaaaaaa"]["competing_with"] == ["gh_bbbbbbbbbbbb"]
    assert ghosts["gh_aaaaaaaaaaaa"]["candidate_matches"] == [{"decision_id": "D-004", "rank": 1}]
    assert ghosts["gh_bbbbbbbbbbbb"]["candidate_matches"] is None
    assert ghosts["gh_cccccccccccc"]["competing_with"] == []
    assert body["last_event_id"] == "7-0"


def test_graph_never_shows_another_sandbox(
    client: ContractClient, db: psycopg.Connection, visitor: tuple[uuid.UUID, uuid.UUID]
) -> None:
    seed_sandbox = db.execute("SELECT sandbox_id FROM sandboxes WHERE kind = 'seed'").fetchone()
    assert seed_sandbox is not None
    _ghost(db, seed_sandbox[0], "gh_seedseedseed")
    assert client.get(f"{V1}/graph").json()["ghosts"] == []


# ---------------------------------------------------------------- /decisions/{id}


def test_decision_detail(
    client: ContractClient, db: psycopg.Connection, visitor: tuple[uuid.UUID, uuid.UUID]
) -> None:
    _, sandbox_id = visitor
    _ghost(db, sandbox_id, "gh_aaaaaaaaaaaa")
    db.execute(
        "UPDATE decision_evidence SET reconciled = false"
        " WHERE sandbox_id = %s AND decision_id = 'D-004' AND version = 3",
        (sandbox_id,),
    )
    body = client.get(f"{V1}/decisions/D-004").json()
    assert body["decision"]["title"] == "Public launch date"
    assert body["decision"]["current_version"] == 3
    assert [e["version"] for e in body["evidence"]] == [3, 2, 1]
    assert body["evidence"][0]["reconciled"] is False
    assert body["evidence"][0]["quotes"], "seed evidence carries the source quote"
    involvement = {p["person_id"]: p["involvement"] for p in body["people"]}
    assert involvement["P-02"] == "owner"
    assert {involvement[p] for p in ("P-01", "P-03", "P-05")} == {"stakeholder"}
    assert body["people"][0]["involvement"] == "owner"
    assert {(e["from"], e["to"]) for e in body["related"]} == {
        (e["from"], e["to"]) for e in SEED["edges"] if "D-004" in (e["from"], e["to"])
    }
    assert [g["ghost_id"] for g in body["pending_ghosts"]] == ["gh_aaaaaaaaaaaa"]


@pytest.mark.parametrize("decision_id", ["D-999", "nonsense"])
def test_unknown_decision_is_404(
    client: ContractClient, visitor: tuple[uuid.UUID, uuid.UUID], decision_id: str
) -> None:
    assert client.get(f"{V1}/decisions/{decision_id}").status_code == 404


# ---------------------------------------------------------------- /usage


def _spend(
    db: psycopg.Connection, session_id: uuid.UUID | None, cost: str, counted: bool = True
) -> None:
    db.execute(
        "INSERT INTO usage_ledger (session_id, kind, cost_usd, counted)"
        " VALUES (%s, 'classify', %s, %s)",
        (session_id, Decimal(cost), counted),
    )


def test_usage_sums_the_sessions_counted_ledger_rows(
    client: ContractClient, db: psycopg.Connection, visitor: tuple[uuid.UUID, uuid.UUID]
) -> None:
    session_id, _ = visitor
    assert client.get(f"{V1}/usage").json() == {
        "used_usd": 0.0,
        "limit_usd": 0.15,
        "fraction_used": 0.0,
        "state": "ok",
        "global_state": "ok",
    }
    _spend(db, session_id, "0.07")
    _spend(db, session_id, "0.05")
    _spend(db, session_id, "1.00", counted=False)  # a failed attempt
    _spend(db, None, "0.50")  # someone else
    body = client.get(f"{V1}/usage").json()
    assert body["used_usd"] == pytest.approx(0.12)
    assert body["state"] == "near_cap"
    assert body["global_state"] == "ok"

    _spend(db, None, "4.38")  # today's counted total reaches global_daily_usd (5.00)
    assert client.get(f"{V1}/usage").json()["global_state"] == "at_capacity"


def test_usage_thresholds() -> None:
    budget = load_config(CONTRACT, ENV).budget
    zero = Decimal(0)
    assert usage_from_spend(Decimal("0.1199"), zero, budget).state == "ok"
    assert usage_from_spend(Decimal("0.12"), zero, budget).state == "near_cap"
    at_cap = usage_from_spend(Decimal("0.15"), Decimal("4.99"), budget)
    assert (at_cap.state, at_cap.fraction_used, at_cap.global_state) == ("at_capacity", 1, "ok")


# ---------------------------------------------------------------- /health


def _clear_memory_metrics() -> None:
    sync = redis_client()
    sync.delete(metrics.CALLS_KEY, metrics.RECALL_KEY)
    sync.close()


def _model_call(db: psycopg.Connection, sandbox_id: uuid.UUID, *, failed: bool) -> uuid.UUID:
    message_id = _message(db, sandbox_id, "failed" if failed else "processed")
    tokens = 0 if failed else 900
    db.execute(
        "INSERT INTO usage_ledger (sandbox_id, message_id, kind, tokens_in, tokens_out, counted)"
        " VALUES (%s, %s, 'classify', %s, %s, %s)",
        (sandbox_id, message_id, tokens, tokens // 9, not failed),
    )
    return message_id


def test_health_model_provider_follows_recent_calls(
    client: ContractClient, db: psycopg.Connection, visitor: tuple[uuid.UUID, uuid.UUID]
) -> None:
    _, sandbox_id = visitor
    assert "model_provider" not in client.get(f"{V1}/health").json()  # no call yet

    _model_call(db, sandbox_id, failed=False)
    assert client.get(f"{V1}/health").json()["model_provider"] == "ok"

    failed = _model_call(db, sandbox_id, failed=True)
    assert client.get(f"{V1}/health").json()["model_provider"] == "down"

    db.execute(
        "INSERT INTO dead_letters (sandbox_id, message_id, task, error)"
        " VALUES (%s, %s, 'dv.process_message', 'ModelCallError: timeout: read timed out')",
        (sandbox_id, failed),
    )
    assert client.get(f"{V1}/health").json()["model_provider"] == "slow"

    _model_call(db, sandbox_id, failed=False)  # answering again, but a failure is recent
    assert client.get(f"{V1}/health").json()["model_provider"] == "slow"

    db.execute("UPDATE usage_ledger SET created_at = now() - interval '1 hour'")
    _model_call(db, sandbox_id, failed=False)
    assert client.get(f"{V1}/health").json()["model_provider"] == "ok"


def test_health_reports_hindsight_calls_and_recall_latency(
    client: ContractClient, memory: InMemoryMemoryLayer
) -> None:
    _clear_memory_metrics()
    recorder = metrics.Recorder(redis_client())
    timed = metrics.InstrumentedMemoryLayer(memory, recorder)
    timed.recall_candidates("dv-seed", query="launch date")
    timed.ready()  # the health probe is not counted
    now = time.time()
    for ms in (40, 80, 120):
        recorder.record("recall_candidates", ms / 1000, now=now)
    recorder.record("recall_candidates", 9.0, now=now - 2 * metrics.WINDOW_SECONDS)  # too old

    body = client.get(f"{V1}/health").json()
    assert body["hindsight_calls"] == 4
    assert body["recall_p95_ms"] == 120
    _clear_memory_metrics()


def test_health_when_everything_answers(
    client: ContractClient, db: psycopg.Connection, visitor: tuple[uuid.UUID, uuid.UUID]
) -> None:
    _, sandbox_id = visitor
    _message(db, sandbox_id, "queued")
    _message(db, sandbox_id, "queued")
    done = _message(db, sandbox_id, "processed")
    db.execute(
        "UPDATE messages SET processed_at = created_at + interval '1.5 seconds'"
        " WHERE message_id = %s",
        (done,),
    )
    db.execute(
        "UPDATE decision_evidence SET reconciled = false WHERE sandbox_id = %s", (sandbox_id,)
    )
    flagged = db.execute(
        "SELECT count(*) FROM decision_evidence WHERE sandbox_id = %s", (sandbox_id,)
    ).fetchone()[0]  # type: ignore[index]
    _clear_memory_metrics()

    body = client.get(f"{V1}/health").json()
    assert body == {
        "demo_state": "live",
        "memory_layer": "ok",
        "queue_depth": 2,
        "p95_latency_ms": 1500,
        "reconciliation_flags": flagged,
        "hindsight_calls": 0,
    }


def test_health_omits_latency_without_processed_messages(client: ContractClient) -> None:
    body = client.get(f"{V1}/health").json()
    assert "p95_latency_ms" not in body
    assert body["queue_depth"] == 0


def test_health_reports_a_down_or_slow_memory_layer(
    client: ContractClient, memory: InMemoryMemoryLayer, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory.fail = "unreachable"
    assert client.get(f"{V1}/health").json()["memory_layer"] == "down"
    memory.fail = None

    def slow_ready() -> bool:
        time.sleep(0.3)
        return True

    monkeypatch.setattr(memory, "ready", slow_ready)
    monkeypatch.setattr(health, "PROBE_TIMEOUT_SECONDS", 0.1)
    assert client.get(f"{V1}/health").json()["memory_layer"] == "slow"


def test_health_rests_when_postgres_is_unreachable(
    client: ContractClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    _clear_memory_metrics()
    body = client.get(f"{V1}/health").json()
    assert body == {"demo_state": "resting", "memory_layer": "ok", "hindsight_calls": 0}


def test_health_rests_without_redis(client: ContractClient) -> None:
    redis_client = app.state.redis
    app.state.redis = None
    try:
        assert client.get(f"{V1}/health").json()["demo_state"] == "resting"
    finally:
        app.state.redis = redis_client


def test_health_says_when_slack_is_disabled(
    client: ContractClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = app.state.config
    slack = config.slack.model_copy(update={"enabled": False})
    monkeypatch.setattr(app.state, "config", config.model_copy(update={"slack": slack}))
    assert client.get(f"{V1}/health").json()["slack"] == "disabled"
