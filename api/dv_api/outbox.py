"""Transactional outbox: event writer, Redis stream publisher and the sweeper.

Contract: ``contracts/ghost-state-machine.md`` sections 3 and 6, ``contracts/events.schema.json``.

* :func:`write_event` inserts one ``event_log`` row with ``seq`` from ``next_event_seq``. It runs
  inside the caller's transaction, so the event commits or rolls back with the change it describes.
  ``next_event_seq`` updates the sandbox row, which holds that row lock until commit, so events of
  one sandbox commit in ``seq`` order.
* :func:`publish_sandbox` appends every unpublished row of a sandbox to ``sbx:{sandbox_id}:events``
  in ``seq`` order, then sets ``stream_id`` and ``published_at``. Call it after commit.
* :func:`sweep` publishes every sandbox that still has unpublished rows. :func:`run_sweeper` calls
  it at startup and then every ``events.outbox_sweep_seconds``, so a crash between commit and
  publish delays an event by at most one sweep interval and never loses it.

Exactly once on the stream: each entry is added with the explicit ID ``{seq}-0``. If a publisher
dies after ``XADD`` but before recording ``published_at``, the republish is refused by Redis (the ID
is not greater than the stream's last ID) and the row is simply marked published. Publishers of one
sandbox are serialized by a transaction-scoped advisory lock, so entries are always added in order.
"""

import json
import logging
import os
import threading
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import psycopg
import redis
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from dv_api.db import connect

log = logging.getLogger(__name__)

# contracts/config.yaml events.*; DV-020's config loader will supply these.
DEFAULT_STREAM_MAXLEN = 1000
DEFAULT_SWEEP_SECONDS = 5.0

# Bound on each Redis connect and reply. A publish holds the sandbox's advisory lock while it talks
# to Redis, so without a bound a stalled Redis would hang the caller and block the sweeper.
REDIS_TIMEOUT_SECONDS = 2.0

# contracts/events.schema.json properties.type.enum (a drift test keeps these equal).
EVENT_TYPES = frozenset(
    {
        "decision.created",
        "decision.revised",
        "decision.withdrawn",
        "ghost.proposed",
        "ghost.competing",
        "ghost.rejected",
        "ghost.expired",
        "adversary.challenge",
        "evidence.ready",
        "evidence.unavailable",
        "message.failed",
        "usage.updated",
        "system.degraded",
        "system.resync",
    }
)
ORIGINS = frozenset({"external", "system"})

# Namespace for the two-key advisory lock form; the second key is the sandbox hash.
_LOCK_CLASS = 0x44564F42  # "DVOB"


def stream_key(sandbox_id: UUID | str) -> str:
    return f"sbx:{sandbox_id}:events"


def lock_publisher(conn: psycopg.Connection, sandbox_id: UUID | str) -> None:
    """Hold the sandbox's publisher lock until the caller's transaction ends.

    While it is held no publisher of this sandbox can add to its stream. The sandbox sweep takes it
    to remove the outbox rows, so no publish can recreate a stream it is about to delete.
    """
    conn.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (_LOCK_CLASS, str(sandbox_id)))


def stream_id_for(seq: int) -> str:
    """Redis entry ID of the event with this ``seq``. It is also the SSE id and ``event_id``."""
    return f"{seq}-0"


def write_event(
    conn: psycopg.Connection,
    sandbox_id: UUID | str,
    event_type: str,
    *,
    transaction_id: UUID | str,
    origin: str,
    payload: dict[str, Any],
    caused_by_visitor: bool = False,
) -> int:
    """Write one outbox row in the caller's open transaction and return its ``seq``."""
    if event_type not in EVENT_TYPES:
        raise ValueError(f"unknown event type {event_type!r}")
    if origin not in ORIGINS:
        raise ValueError(f"unknown origin {origin!r}")
    row = conn.execute(
        "INSERT INTO event_log (sandbox_id, seq, type, transaction_id, origin,"
        " caused_by_visitor, payload)"
        " SELECT %(sbx)s, s.seq, %(type)s, %(txn)s, %(origin)s, %(cbv)s, %(payload)s"
        " FROM next_event_seq(%(sbx)s) AS s(seq) WHERE s.seq IS NOT NULL"
        " RETURNING seq",
        {
            "sbx": sandbox_id,
            "type": event_type,
            "txn": transaction_id,
            "origin": origin,
            "cbv": caused_by_visitor,
            "payload": Jsonb(payload),
        },
    ).fetchone()
    if row is None:
        raise LookupError(f"sandbox {sandbox_id} does not exist")
    return int(row[0])


def _envelope(sandbox_id: UUID, row: tuple[Any, ...]) -> dict[str, Any]:
    seq, event_type, transaction_id, origin, caused_by_visitor, payload, ts = row
    return {
        "event_id": stream_id_for(seq),
        "sandbox_id": str(sandbox_id),
        "type": event_type,
        "version_counter": seq,
        "origin": origin,
        "transaction_id": str(transaction_id),
        "ts": ts.isoformat(),
        "caused_by_visitor": caused_by_visitor,
        "payload": payload,
    }


def _already_added(exc: redis.ResponseError) -> bool:
    return "equal or smaller than the target stream top item" in str(exc)


def publish_sandbox(
    conn: psycopg.Connection,
    r: redis.Redis,
    sandbox_id: UUID | str,
    *,
    maxlen: int = DEFAULT_STREAM_MAXLEN,
) -> int:
    """Publish the sandbox's unpublished events in ``seq`` order. Returns how many were marked.

    ``conn`` must not be inside a transaction: this opens and commits its own. Inside one, it would
    put uncommitted events on the stream, and after a rollback the event that reuses the ``seq``
    would be taken for already added and lost, so that is an error. If Redis fails, the transaction
    rolls back and the rows stay unpublished for the next attempt.
    """
    if conn.info.transaction_status in (TransactionStatus.INTRANS, TransactionStatus.INERROR):
        raise RuntimeError("publish_sandbox called inside an open transaction; commit first")
    sbx = UUID(str(sandbox_id))
    key = stream_key(sbx)
    with conn.transaction():
        lock_publisher(conn, sbx)
        rows = conn.execute(
            "SELECT seq, type, transaction_id, origin::text, caused_by_visitor, payload, ts"
            " FROM event_log WHERE sandbox_id = %s AND published_at IS NULL ORDER BY seq",
            (sbx,),
        ).fetchall()
        for row in rows:
            envelope = _envelope(sbx, row)
            entry_id = envelope["event_id"]
            try:
                r.xadd(
                    key,
                    {"data": json.dumps(envelope, separators=(",", ":"))},
                    id=entry_id,
                    maxlen=maxlen,
                    approximate=True,
                )
            except redis.ResponseError as exc:
                if not _already_added(exc):
                    raise
                log.info("outbox: %s %s was already on the stream", key, entry_id)
            conn.execute(
                "UPDATE event_log SET stream_id = %s, published_at = now()"
                " WHERE sandbox_id = %s AND seq = %s",
                (entry_id, sbx, row[0]),
            )
    return len(rows)


def sweep(conn: psycopg.Connection, r: redis.Redis, *, maxlen: int = DEFAULT_STREAM_MAXLEN) -> int:
    """Publish every sandbox with unpublished events. Returns the number of rows published."""
    with conn.transaction():
        sandboxes = [
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT sandbox_id FROM event_log WHERE published_at IS NULL"
            )
        ]
    published = 0
    for sbx in sandboxes:
        try:
            published += publish_sandbox(conn, r, sbx, maxlen=maxlen)
        except (redis.RedisError, psycopg.Error):
            log.exception("outbox: publishing sandbox %s failed; retrying next sweep", sbx)
    if published:
        log.info("outbox: sweeper published %d event(s)", published)
    return published


@dataclass
class SweeperSettings:
    database_url: str | None = None
    redis_url: str | None = None
    interval_seconds: float = DEFAULT_SWEEP_SECONDS
    maxlen: int = DEFAULT_STREAM_MAXLEN


def redis_client(url: str | None = None) -> redis.Redis:
    target = url or os.environ.get("REDIS_URL")
    if not target:
        raise RuntimeError("REDIS_URL is not set")
    return redis.Redis.from_url(
        target,
        socket_timeout=REDIS_TIMEOUT_SECONDS,
        socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
    )


def run_sweeper(settings: SweeperSettings, stop: threading.Event | None = None) -> None:
    """Sweep once at startup, then every ``interval_seconds`` until ``stop`` is set."""
    stop = stop or threading.Event()
    r = redis_client(settings.redis_url)
    conn: psycopg.Connection | None = None
    try:
        while True:
            try:
                if conn is None or conn.closed:
                    conn = connect(settings.database_url, autocommit=True)
                sweep(conn, r, maxlen=settings.maxlen)
            except (redis.RedisError, psycopg.Error):
                log.exception("outbox: sweep failed; retrying in %ss", settings.interval_seconds)
            if stop.wait(settings.interval_seconds):
                return
    finally:
        if conn is not None:
            conn.close()
        r.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run_sweeper(
        SweeperSettings(
            interval_seconds=float(os.environ.get("OUTBOX_SWEEP_SECONDS", DEFAULT_SWEEP_SECONDS)),
            maxlen=int(os.environ.get("STREAM_MAXLEN", DEFAULT_STREAM_MAXLEN)),
        )
    )


if __name__ == "__main__":
    main()
