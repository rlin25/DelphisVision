"""DV-015 contract test: one suite, run against every `MemoryLayer` implementation.

- `fake`: `InMemoryMemoryLayer`.
- `hindsight`: `HindsightMemoryLayer` over HTTP against `hindsight_stub` (the measured wire shapes).
- `hindsight-live`: `HindsightMemoryLayer` against a real server. Runs only when HINDSIGHT_URL is
  set (the nightly job); HINDSIGHT_API_KEY is sent as a bearer token when present.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from hindsight_stub import HindsightStub

from dv_api.memory import (
    BankConfig,
    DecisionVersionText,
    Evidence,
    HindsightMemoryLayer,
    InMemoryMemoryLayer,
    MemoryLayer,
    MemoryLayerError,
    RetainHandle,
)

SEED = json.loads((Path(__file__).resolve().parents[1] / "seed" / "seed.json").read_text())
SEED_CLOCK = date(2026, 12, 2)
LIVE_URL = os.environ.get("HINDSIGHT_URL", "")


def _render(text: str) -> str:
    def one(m: re.Match[str]) -> str:
        d = SEED_CLOCK + timedelta(days=int(m.group(2)))
        return f"{d:%B} {d.day}" if m.group(1) == "long" else f"{d:%b} {d.day}"

    return re.sub(r"\{\{date_(long|short):\+(\d+)\}\}", one, text)


def seed_version(
    decision_id: str, version: int, source_message_id: str = "seed"
) -> DecisionVersionText:
    d = next(x for x in SEED["decisions"] if x["decision_id"] == decision_id)
    v = next(x for x in d["versions"] if x["version"] == version)
    return DecisionVersionText(
        decision_id=decision_id,
        version=version,
        text=_render(v["text"]),
        team=d["team"],
        author=v["author"],
        source_message_id=source_message_id,
        occurred_at=datetime.combine(SEED_CLOCK, datetime.min.time(), UTC)
        - timedelta(days=v["days_ago"]),
    )


# ---------------------------------------------------------------------- fixtures


class Env:
    def __init__(self, layer: MemoryLayer, live: bool) -> None:
        self.layer = layer
        self.live = live
        self.banks: list[str] = []

    def bank(self) -> str:
        bank_id = f"dv-test-{uuid.uuid4().hex[:12]}"
        self.banks.append(bank_id)
        return bank_id

    def new_bank(self) -> str:
        bank_id = self.bank()
        self.layer.create_bank(bank_id, BankConfig())
        return bank_id

    def wait_ready(self, bank_id: str, handle: RetainHandle) -> Evidence:
        deadline = time.monotonic() + (90 if self.live else 5)
        while True:
            ev = self.layer.evidence_for(bank_id, handle)
            if ev.status != "gathering" or time.monotonic() > deadline:
                return ev
            time.sleep(2 if self.live else 0.01)

    def retain_all(self, bank_id: str, versions: list[DecisionVersionText]) -> list[Evidence]:
        handles = [self.layer.retain_version(bank_id, v) for v in versions]
        return [self.wait_ready(bank_id, h) for h in handles]


@pytest.fixture(scope="module")
def stub() -> Iterator[HindsightStub]:
    server = HindsightStub().start()
    yield server
    server.stop()


IMPLEMENTATIONS = [
    "fake",
    "hindsight",
    pytest.param(
        "hindsight-live",
        marks=pytest.mark.skipif(not LIVE_URL, reason="HINDSIGHT_URL not set (nightly job only)"),
    ),
]


@pytest.fixture(params=IMPLEMENTATIONS)
def env(request: pytest.FixtureRequest, stub: HindsightStub) -> Iterator[Env]:
    if request.param == "fake":
        e = Env(InMemoryMemoryLayer(consolidation_polls=1), live=False)
    elif request.param == "hindsight":
        e = Env(HindsightMemoryLayer(stub.url, timeout_seconds=2, poll_interval_seconds=0), False)
    else:
        layer = HindsightMemoryLayer(
            LIVE_URL, api_key=os.environ.get("HINDSIGHT_API_KEY") or None, clone_timeout_seconds=60
        )
        e = Env(layer, live=True)
    yield e
    for bank_id in e.banks:
        e.layer.delete_bank(bank_id)


@pytest.fixture(params=["fake", "hindsight"])
def broken(request: pytest.FixtureRequest) -> Callable[[str], MemoryLayer]:
    """A layer whose server is gone (`unreachable`) or too slow (`timeout`)."""

    def make(kind: str) -> MemoryLayer:
        if request.param == "fake":
            fake = InMemoryMemoryLayer()
            fake.fail = kind  # type: ignore[assignment]
            return fake
        if kind == "unreachable":
            return HindsightMemoryLayer("http://127.0.0.1:9", timeout_seconds=1)
        slow = request.getfixturevalue("stub")
        slow.delay_seconds = 0.5
        request.addfinalizer(lambda: setattr(slow, "delay_seconds", 0.0))
        return HindsightMemoryLayer(slow.url, timeout_seconds=0.1)

    return make


# ---------------------------------------------------------------------- the contract


def test_satisfies_protocol(env: Env) -> None:
    assert isinstance(env.layer, MemoryLayer)
    assert env.layer.ready() is True


def test_retain_moves_evidence_from_gathering_to_ready(env: Env) -> None:
    bank = env.new_bank()
    handle = env.layer.retain_version(bank, seed_version("D-004", 1))
    assert handle.decision_id == "D-004" and handle.version == 1
    first = env.layer.evidence_for(bank, handle)
    assert first.status in ("gathering", "ready")
    ev = env.wait_ready(bank, handle)
    assert ev.status == "ready"
    assert ev.observation_id


def test_revision_brings_history_and_quotes_with_source(env: Env) -> None:
    bank = env.new_bank()
    env.retain_all(bank, [seed_version("D-004", 1)])
    msg = str(uuid.uuid4())  # sim chat message UUID
    [ev] = env.retain_all(bank, [seed_version("D-004", 2, source_message_id=msg)])
    assert ev.status == "ready"
    assert len(ev.history) >= 1, "an earlier belief is kept"
    assert any(q.source_message_id == msg for q in ev.quotes), ev.quotes
    changed = [h.changed_at for h in ev.history if h.changed_at is not None]
    assert changed == sorted(changed), "history is oldest first"


def test_recall_returns_distinct_ranked_decisions(env: Env) -> None:
    bank = env.new_bank()
    env.retain_all(
        bank,
        [seed_version("D-004", 1), seed_version("D-003", 1), seed_version("D-004", 2)]
        + [seed_version("D-016", 1), seed_version("D-004", 3)],
    )
    got = env.layer.recall_candidates(bank, query="Actually, let's push the launch back a month")
    ids = [c.decision_id for c in got]
    assert "D-004" in ids
    assert len(ids) == len(set(ids)) <= 3
    assert [c.rank for c in got] == list(range(1, len(got) + 1))
    assert all(re.fullmatch(r"D-\d{3}", i) for i in ids)
    assert len(env.layer.recall_candidates(bank, query="billing provider Stripe Paddle", k=1)) <= 1


def test_clone_copies_memory_and_isolates_writes(env: Env) -> None:
    source = env.new_bank()
    env.retain_all(source, [seed_version("D-004", 1), seed_version("D-003", 1)])
    target = env.bank()
    env.layer.clone_bank(source, target)

    query = "when is the public launch"
    assert "D-004" in [c.decision_id for c in env.layer.recall_candidates(target, query=query)]

    env.retain_all(target, [seed_version("D-007", 1)])
    pricing = "Pro plan priced per seat per month"
    in_target = env.layer.recall_candidates(target, query=pricing)
    in_source = env.layer.recall_candidates(source, query=pricing)
    assert "D-007" in [c.decision_id for c in in_target]
    assert "D-007" not in [c.decision_id for c in in_source], "a write in the clone leaked back"


def test_delete_is_idempotent(env: Env) -> None:
    bank = env.new_bank()
    env.layer.delete_bank(bank)
    env.layer.delete_bank(bank)
    env.layer.delete_bank(f"dv-test-never-{uuid.uuid4().hex[:8]}")


def test_llm_stats_count_retains(env: Env) -> None:
    bank = env.new_bank()
    before = env.layer.llm_stats(bank)
    env.retain_all(bank, [seed_version("D-003", 1)])
    after = env.layer.llm_stats(bank)
    assert after.total > before.total
    assert 0 <= after.success <= after.total


@pytest.mark.parametrize("kind", ["unreachable", "timeout"])
def test_failures_raise_memory_layer_error(broken: Callable[[str], MemoryLayer], kind: str) -> None:
    layer = broken(kind)
    assert layer.ready() is False
    with pytest.raises(MemoryLayerError) as err:
        layer.recall_candidates("dv-test-any", query="push the launch back")
    assert err.value.kind == kind
