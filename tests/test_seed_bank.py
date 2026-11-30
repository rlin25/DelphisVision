"""DV-034: the seed bank builder. Done when the `dv-seed` bank clones cleanly (spike S7).

Runs against the in-memory fake and against `HindsightMemoryLayer` over `hindsight_stub`.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import psycopg
import pytest
import redis
from config_values import CONTRACT, ENV
from hindsight_stub import HindsightStub

from dv_api.config import load_config
from dv_api.db.migrate import migrate
from dv_api.memory import (
    BankConfig,
    DecisionVersionText,
    HindsightMemoryLayer,
    InMemoryMemoryLayer,
    MemoryLayer,
    RetainHandle,
)
from dv_api.seed import load_moment, load_seed
from dv_api.seed_bank import (
    BuildResult,
    SeedBankError,
    build_seed_bank,
    fingerprint,
    run,
    seed_bank_key,
    seed_versions,
)

REPO = Path(__file__).resolve().parent.parent
SEED_PATH = REPO / "seed" / "seed.json"
SEED_RAW = SEED_PATH.read_bytes()
SEED = json.loads(SEED_RAW)
CLOCK = load_moment({"SEED_CLOCK": "2026-12-02"})


class Recording:
    """Wraps a layer, recording retains and the seed sandbox's state at each one."""

    def __init__(self, inner: MemoryLayer, conn: psycopg.Connection, bank_id: str) -> None:
        self.inner = inner
        self.conn = conn
        self.bank_id = bank_id
        self.retained: list[DecisionVersionText] = []
        self.states: set[str] = set()

    def retain_version(self, bank_id: str, v: DecisionVersionText) -> RetainHandle:
        row = self.conn.execute(
            "SELECT state FROM sandboxes WHERE bank_id = %s", (self.bank_id,)
        ).fetchone()
        self.states.add(row[0] if row else "missing")
        self.retained.append(v)
        return self.inner.retain_version(bank_id, v)

    def __getattr__(self, name: str) -> object:
        return getattr(self.inner, name)


@pytest.fixture
def db(db_url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(db_url, autocommit=True) as c:
        migrate(c)
        yield c


@pytest.fixture
def r() -> Iterator[redis.Redis]:
    url = os.environ.get("REDIS_URL")
    if not url:
        pytest.skip("REDIS_URL not set; run `make test` for Redis tests")
    client = redis.Redis.from_url(url)
    yield client
    client.close()


@pytest.fixture
def bank_id(r: redis.Redis) -> Iterator[str]:
    # Unique per test: Redis is shared by parallel runs, each Postgres database is not.
    bank = f"dv-seed-{uuid.uuid4().hex[:8]}"
    yield bank
    r.delete(seed_bank_key(bank))


@pytest.fixture(scope="module")
def stub() -> Iterator[HindsightStub]:
    server = HindsightStub().start()
    yield server
    server.stop()


@pytest.fixture(params=["fake", "hindsight"])
def layer(request: pytest.FixtureRequest) -> MemoryLayer:
    if request.param == "fake":
        return InMemoryMemoryLayer(consolidation_polls=2)
    stub = request.getfixturevalue("stub")
    return HindsightMemoryLayer(stub.url, timeout_seconds=2, poll_interval_seconds=0)


def _build(
    conn: psycopg.Connection, memory: MemoryLayer, r: redis.Redis, bank_id: str, **kw: object
) -> BuildResult:
    seed_raw = kw.pop("seed_raw", SEED_RAW)
    args: dict[str, Any] = {
        "now": CLOCK,
        "bank_id": bank_id,
        "bank_config": BankConfig(),
        "poll_interval_seconds": 0,
        "give_up_seconds": 5,
        "sleep": lambda _s: None,
        **kw,
    }
    return build_seed_bank(conn, memory, r, seed_raw, **args)  # type: ignore[arg-type]


def _state(conn: psycopg.Connection, bank_id: str) -> str | None:
    row = conn.execute("SELECT state FROM sandboxes WHERE bank_id = %s", (bank_id,)).fetchone()
    return row[0] if row else None


def test_versions_are_every_seed_version_oldest_first() -> None:
    versions = seed_versions(SEED, CLOCK)
    assert len(versions) == 32
    assert [v.occurred_at for v in versions] == sorted(v.occurred_at for v in versions)
    d004 = [v for v in versions if v.decision_id == "D-004"]
    assert [v.version for v in d004] == [1, 2, 3]
    assert d004[-1].text == "Public launch moved to February 24."  # same rendering as the loader


def test_seed_bank_is_built_in_order_and_clones_cleanly(
    db: psycopg.Connection, r: redis.Redis, bank_id: str, layer: MemoryLayer
) -> None:
    rec = Recording(layer, db, bank_id)
    result = _build(db, rec, r, bank_id)  # type: ignore[arg-type]

    assert not result.skipped and result.versions == 32
    assert rec.retained == seed_versions(SEED, CLOCK)
    assert rec.states == {"provisioning"}  # visitors cannot copy a half-built seed
    assert _state(db, bank_id) == "ready"  # where DV-021's provisioning looks
    marker = r.hgetall(seed_bank_key(bank_id))
    assert marker[b"fingerprint"].decode() == fingerprint(SEED_RAW, BankConfig())
    assert marker[b"load_date"] == b"2026-12-02"

    # Every version is consolidated: D-004's observation holds both revisions, oldest first.
    d004 = [v for v in rec.retained if v.decision_id == "D-004"]
    ev = layer.evidence_for(bank_id, RetainHandle(None, None, "D-004", 3))
    assert ev.status == "ready"
    assert len(ev.history) == 2
    assert [q.text for q in ev.quotes] == [d004[1].text, d004[2].text]

    # S7: a visitor clone of the built bank recalls every decision, and writes stay in the clone.
    visitor = f"dv-{uuid.uuid4()}"
    layer.clone_bank(bank_id, visitor)
    try:
        for d in SEED["decisions"]:
            latest = max(d["versions"], key=lambda v: v["version"])
            query = f"{d['decision_id']} {latest['text']}"
            found = [c.decision_id for c in layer.recall_candidates(visitor, query=query, k=3)]
            assert d["decision_id"] in found
        revision = replace(d004[-1], version=4, text="Public launch moved to March 3.")
        layer.retain_version(visitor, revision)
        assert layer.evidence_for(bank_id, RetainHandle(None, None, "D-004", 4)).history == (
            ev.history
        )
    finally:
        layer.delete_bank(visitor)


def test_rerun_is_skipped_when_ready_and_current(
    db: psycopg.Connection, r: redis.Redis, bank_id: str
) -> None:
    memory = InMemoryMemoryLayer()
    _build(db, memory, r, bank_id)
    rec = Recording(memory, db, bank_id)

    again = _build(db, rec, r, bank_id)
    assert again.skipped and rec.retained == []
    assert _state(db, bank_id) == "ready"

    forced = _build(db, rec, r, bank_id, force=True)
    assert not forced.skipped and len(rec.retained) == 32


@pytest.mark.parametrize("change", ["seed", "settings", "postgres_reloaded", "marker_lost"])
def test_rerun_rebuilds_when_anything_changed(
    db: psycopg.Connection, r: redis.Redis, bank_id: str, change: str
) -> None:
    memory = InMemoryMemoryLayer()
    _build(db, memory, r, bank_id)
    kw: dict[str, object] = {}
    if change == "seed":
        kw["seed_raw"] = SEED_RAW + b"\n"
    elif change == "settings":
        kw["bank_config"] = BankConfig(retain_extraction_mode="concise")
    elif change == "postgres_reloaded":
        load_seed(db, SEED, now=CLOCK, bank_id=bank_id, state="provisioning")
    else:
        r.delete(seed_bank_key(bank_id))
    rec = Recording(memory, db, bank_id)

    assert not _build(db, rec, r, bank_id, **kw).skipped
    assert len(rec.retained) == 32 and _state(db, bank_id) == "ready"


def test_hindsight_outage_leaves_the_seed_unready(
    db: psycopg.Connection, r: redis.Redis, bank_id: str
) -> None:
    memory = InMemoryMemoryLayer()
    _build(db, memory, r, bank_id)
    memory.fail = "unreachable"

    with pytest.raises(SeedBankError, match="unreachable"):
        _build(db, memory, r, bank_id, force=True)
    assert _state(db, bank_id) == "provisioning"
    assert not r.exists(seed_bank_key(bank_id))

    memory.fail = None  # a rerun recovers
    assert not _build(db, memory, r, bank_id).skipped
    assert _state(db, bank_id) == "ready"


def test_consolidation_that_never_finishes_fails_the_build(
    db: psycopg.Connection, r: redis.Redis, bank_id: str
) -> None:
    memory = InMemoryMemoryLayer()
    memory.stall = True
    with pytest.raises(SeedBankError, match="not consolidated"):
        _build(db, memory, r, bank_id, give_up_seconds=0)
    assert _state(db, bank_id) == "provisioning"


def test_a_clone_that_loses_decisions_fails_the_build(
    db: psycopg.Connection, r: redis.Redis, bank_id: str
) -> None:
    class LossyClone(InMemoryMemoryLayer):
        def clone_bank(self, source_bank_id: str, target_bank_id: str) -> None:
            super().clone_bank(source_bank_id, target_bank_id)
            self.banks[target_bank_id].observations.clear()

    memory = LossyClone()
    with pytest.raises(SeedBankError, match="does not recall"):
        _build(db, memory, r, bank_id)
    assert _state(db, bank_id) == "provisioning"
    assert list(memory.banks) == [bank_id]  # the check clone was removed


def test_needs_an_autocommit_connection(
    db_url: str, r: redis.Redis, bank_id: str
) -> None:  # fmt: skip
    with psycopg.connect(db_url) as conn, pytest.raises(RuntimeError, match="autocommit"):
        _build(conn, InMemoryMemoryLayer(), r, bank_id)


def test_cli_builds_then_skips(
    db_url: str,
    r: redis.Redis,
    bank_id: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("SEED_CLOCK", "2026-12-02")
    config = load_config(CONTRACT, ENV)
    config = config.model_copy(
        update={"seed": config.seed.model_copy(update={"seed_bank_id": bank_id})}
    )
    memory = InMemoryMemoryLayer()

    assert run(config, SEED_PATH, force=False, verify=True, memory=memory, r=r) == 0
    assert f"seed bank {bank_id} built: 32 versions" in capsys.readouterr().out
    assert run(config, SEED_PATH, force=False, verify=True, memory=memory, r=r) == 0
    assert "is ready and current" in capsys.readouterr().out

    memory.fail = "unreachable"
    assert run(config, SEED_PATH, force=True, verify=True, memory=memory, r=r) == 1
    assert "not ready" in capsys.readouterr().err
