"""Memory layer call counts and recall latency for the health panel (DV-075).

``dv_api.memory.metrics`` against the real Redis; the memory layer is the in-memory fake.
"""

import asyncio
import os
import time
from collections.abc import Iterator

import pytest
import redis
import redis.asyncio as aioredis

from dv_api.memory import BankConfig, InMemoryMemoryLayer, MemoryLayer, MemoryLayerError, metrics


@pytest.fixture
def sync_redis() -> Iterator[redis.Redis]:
    url = os.environ.get("REDIS_URL")
    if not url:
        pytest.skip("REDIS_URL not set")
    client = redis.Redis.from_url(url)
    client.delete(metrics.CALLS_KEY, metrics.RECALL_KEY)
    yield client
    client.delete(metrics.CALLS_KEY, metrics.RECALL_KEY)
    client.close()


def read(now: float | None = None) -> dict[str, int]:
    async def go() -> dict[str, int]:
        r = aioredis.Redis.from_url(os.environ["REDIS_URL"])
        try:
            return await metrics.read_metrics(r, now=now)
        finally:
            await r.aclose()

    return asyncio.run(go())


def test_wrapper_is_a_memory_layer_and_counts_every_call_but_ready(
    sync_redis: redis.Redis,
) -> None:
    fake = InMemoryMemoryLayer()
    timed = metrics.InstrumentedMemoryLayer(fake, metrics.Recorder(sync_redis))
    assert isinstance(timed, MemoryLayer)
    timed.create_bank("dv-t", BankConfig())
    timed.recall_candidates("dv-t", query="launch")
    assert timed.ready()
    fake.fail = "unreachable"
    with pytest.raises(MemoryLayerError):
        timed.recall_candidates("dv-t", query="launch")  # a failed call is still a call
    body = read()
    assert body["hindsight_calls"] == 3
    assert "recall_p95_ms" in body


def test_only_the_last_hour_counts(sync_redis: redis.Redis) -> None:
    recorder = metrics.Recorder(sync_redis)
    now = time.time()
    recorder.record("retain_version", 0.2, now=now - metrics.WINDOW_SECONDS - 5)
    assert read(now) == {"hindsight_calls": 0}
    recorder.record("recall_candidates", 0.25, now=now)
    assert read(now) == {"hindsight_calls": 1, "recall_p95_ms": 250}


def test_recording_never_fails_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REDIS_URL", raising=False)
    timed = metrics.InstrumentedMemoryLayer(InMemoryMemoryLayer())
    timed.create_bank("dv-t", BankConfig())  # no Redis configured: nothing recorded

    dead = redis.Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.1)
    timed = metrics.InstrumentedMemoryLayer(InMemoryMemoryLayer(), metrics.Recorder(dead))
    timed.create_bank("dv-t", BankConfig())
    assert timed.recall_candidates("dv-t", query="x") == []


def test_p95_is_nearest_rank() -> None:
    assert metrics.p95([5]) == 5
    assert metrics.p95(list(range(1, 101))) == 95
    assert metrics.p95([300, 10, 20]) == 300
