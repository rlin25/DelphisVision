"""Memory layer call counts and recall latency for the health panel (DV-075).

Every process that talks to Hindsight (API, worker, sweepers) builds its adapter with
:func:`dv_api.memory.memory_from_config`, which wraps it in :class:`InstrumentedMemoryLayer`. Each
call except ``ready()`` (the health probe itself) is added to a Redis sorted set scored by time;
``recall_candidates`` also adds its duration to a second one. ``GET /health`` reads the last hour
from both (:func:`read_metrics`).

Recording is best effort: one pipelined Redis round trip with a short timeout, skipped when
``REDIS_URL`` is not set, and any Redis error is logged and dropped. A Hindsight call never fails
or waits long because the metrics could not be written.
"""

import logging
import math
import os
import time
import uuid
from collections.abc import Callable
from typing import TypeVar

import redis
import redis.asyncio as aioredis

from .protocol import (
    BankConfig,
    Candidate,
    DecisionVersionText,
    Evidence,
    LlmStats,
    MemoryLayer,
    RetainHandle,
)

log = logging.getLogger(__name__)

CALLS_KEY = "dv:health:hindsight_calls"
RECALL_KEY = "dv:health:hindsight_recall_ms"
WINDOW_SECONDS = 3600
REDIS_TIMEOUT_SECONDS = 0.25

T = TypeVar("T")


class Recorder:
    """Writes call samples to Redis. ``client`` None means read ``REDIS_URL`` on first use."""

    def __init__(self, client: redis.Redis | None = None) -> None:
        self._client = client
        self._resolved = client is not None

    def _redis(self) -> redis.Redis | None:
        if not self._resolved:
            url = os.environ.get("REDIS_URL")
            self._client = (
                redis.Redis.from_url(
                    url,
                    socket_timeout=REDIS_TIMEOUT_SECONDS,
                    socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
                )
                if url
                else None
            )
            self._resolved = True
        return self._client

    def record(self, method: str, seconds: float, *, now: float | None = None) -> None:
        client = self._redis()
        if client is None:
            return
        at = time.time() if now is None else now
        member = f"{at:.6f}:{uuid.uuid4().hex[:8]}"
        try:
            pipe = client.pipeline(transaction=False)
            pipe.zadd(CALLS_KEY, {f"{method}:{member}": at})
            pipe.zremrangebyscore(CALLS_KEY, "-inf", at - WINDOW_SECONDS)
            pipe.expire(CALLS_KEY, WINDOW_SECONDS * 2)
            if method == "recall_candidates":
                pipe.zadd(RECALL_KEY, {f"{round(seconds * 1000)}:{member}": at})
                pipe.zremrangebyscore(RECALL_KEY, "-inf", at - WINDOW_SECONDS)
                pipe.expire(RECALL_KEY, WINDOW_SECONDS * 2)
            pipe.execute()
        except (redis.RedisError, OSError):
            log.debug("memory metrics: could not record %s", method, exc_info=True)


class InstrumentedMemoryLayer:
    """A ``MemoryLayer`` that times every call of ``inner`` into ``recorder``."""

    def __init__(self, inner: MemoryLayer, recorder: Recorder | None = None) -> None:
        self.inner = inner
        self.recorder = recorder or Recorder()

    def _timed(self, method: str, call: Callable[[], T]) -> T:
        started = time.monotonic()
        try:
            return call()
        finally:
            self.recorder.record(method, time.monotonic() - started)

    def create_bank(self, bank_id: str, config: BankConfig) -> None:
        self._timed("create_bank", lambda: self.inner.create_bank(bank_id, config))

    def clone_bank(self, source_bank_id: str, target_bank_id: str) -> None:
        self._timed("clone_bank", lambda: self.inner.clone_bank(source_bank_id, target_bank_id))

    def delete_bank(self, bank_id: str) -> None:
        self._timed("delete_bank", lambda: self.inner.delete_bank(bank_id))

    def retain_version(self, bank_id: str, v: DecisionVersionText) -> RetainHandle:
        return self._timed("retain_version", lambda: self.inner.retain_version(bank_id, v))

    def recall_candidates(self, bank_id: str, *, query: str, k: int = 3) -> list[Candidate]:
        return self._timed(
            "recall_candidates", lambda: self.inner.recall_candidates(bank_id, query=query, k=k)
        )

    def evidence_for(self, bank_id: str, handle: RetainHandle) -> Evidence:
        return self._timed("evidence_for", lambda: self.inner.evidence_for(bank_id, handle))

    def ready(self) -> bool:
        return self.inner.ready()  # the health probe: not a call the panel counts

    def llm_stats(self, bank_id: str) -> LlmStats:
        return self._timed("llm_stats", lambda: self.inner.llm_stats(bank_id))


def _text(member: bytes | str) -> str:
    return member.decode() if isinstance(member, bytes) else member


def p95(values: list[int]) -> int:
    """Nearest-rank 95th percentile of a non-empty list."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]


async def read_metrics(r: aioredis.Redis, *, now: float | None = None) -> dict[str, int]:
    """``hindsight_calls`` and, when there was a recall, ``recall_p95_ms`` over the last hour.

    Raises Redis errors; the caller decides what to leave out.
    """
    at = time.time() if now is None else now
    since = at - WINDOW_SECONDS
    pipe = r.pipeline(transaction=False)
    pipe.zcount(CALLS_KEY, since, "+inf")
    pipe.zrangebyscore(RECALL_KEY, since, "+inf")
    calls, recalls = await pipe.execute()
    out = {"hindsight_calls": int(calls)}
    latencies = [int(_text(m).split(":", 1)[0]) for m in recalls]
    if latencies:
        out["recall_p95_ms"] = p95(latencies)
    return out
