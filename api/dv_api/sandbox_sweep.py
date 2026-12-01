"""Sandbox idle expiry: the sweep that ends idle visitor sandboxes and deletes their banks (DV-073).

Contract: ``contracts/ghost-state-machine.md`` section 8, ``contracts/config.yaml`` ``sandbox``.

One process, separate from the API: ``python -m dv_api.sandbox_sweep``. Every
``sandbox.sweep_seconds`` it runs :func:`sweep`, which has two steps:

1. **Expire.** Every ready visitor sandbox past its ``expires_at`` becomes ``expiring`` in one
   statement. From then on no request can use it: a session, the event stream and admission all
   require ``ready``, so the visitor's next ``POST /session`` gets a fresh sandbox. Nothing outside
   Postgres is needed for this step, so a Hindsight or Redis outage never keeps a sandbox alive.
2. **Remove.** Each ``expiring`` sandbox has its rows removed, its Redis stream deleted and its
   Hindsight bank deleted, and only then becomes ``deleted``. Every part is idempotent, so a part
   that fails leaves the sandbox ``expiring`` and the next sweep repeats the removal.

The sandbox row itself stays (state ``deleted``) and so does its session row: the session holds
the salted address hash that the per-address limit counts and the spend the usage ledger points
to. Seed, Slack and synthetic sandboxes have no ``expires_at`` and are never swept. Running a
second copy is harmless: the expire step is one atomic update and removal is idempotent.
"""

import logging
import signal
import sys
import threading
from dataclasses import dataclass
from uuid import UUID

import psycopg
import redis

from dv_api import outbox
from dv_api.config import Config, ConfigError, load_config
from dv_api.db import connect
from dv_api.memory import MemoryLayer, memory_from_config

log = logging.getLogger(__name__)

# The sandbox's rows, children before parents. Decisions cascade to their versions, people links,
# edges and evidence. Ghosts reference messages and decisions without a cascade, and review actions
# reference ghosts, so those go first.
_REMOVED_TABLES = ("review_actions", "ghosts", "event_log", "messages", "decisions", "people")


@dataclass(frozen=True)
class SweepResult:
    expired: int  # ready sandboxes that became expiring in this sweep
    deleted: int  # expiring sandboxes fully removed in this sweep
    retrying: int  # expiring sandboxes left for the next sweep because a part failed


def expire_idle(conn: psycopg.Connection) -> int:
    """Mark each ready visitor sandbox past its ``expires_at`` as ``expiring``; return the count."""
    cur = conn.execute(
        "UPDATE sandboxes SET state = 'expiring'"
        " WHERE kind = 'visitor' AND state = 'ready' AND expires_at IS NOT NULL"
        " AND expires_at <= now()"
    )
    return cur.rowcount


def remove(conn: psycopg.Connection, memory: MemoryLayer, r: redis.Redis, sandbox_id: UUID) -> bool:
    """Remove an expiring sandbox's rows, stream and bank, then mark it ``deleted``.

    Returns whether it is now deleted. On a failure it stays ``expiring`` for the next sweep.
    """
    with conn.transaction():
        row = conn.execute(
            "SELECT bank_id FROM sandboxes WHERE sandbox_id = %s AND state = 'expiring' FOR UPDATE",
            (sandbox_id,),
        ).fetchone()
        if row is None:
            return False
        bank_id: str = row[0]
        # Held until commit, so no publisher can add to the stream after its rows are gone.
        outbox.lock_publisher(conn, sandbox_id)
        for table in _REMOVED_TABLES:
            conn.execute(f"DELETE FROM {table} WHERE sandbox_id = %s", (sandbox_id,))
    try:
        r.delete(outbox.stream_key(sandbox_id))
    except redis.RedisError:
        log.exception("sandbox sweep: stream of %s not deleted; retrying next sweep", sandbox_id)
        return False
    try:
        memory.delete_bank(bank_id)
    except Exception:
        log.exception("sandbox sweep: bank %s not deleted; retrying next sweep", bank_id)
        return False
    conn.execute(
        "UPDATE sandboxes SET state = 'deleted' WHERE sandbox_id = %s AND state = 'expiring'",
        (sandbox_id,),
    )
    return True


def sweep(conn: psycopg.Connection, memory: MemoryLayer, r: redis.Redis) -> SweepResult:
    """Expire idle sandboxes, then remove every expiring one (new or left by an earlier sweep).

    ``conn`` must be in autocommit mode: each sandbox's removal commits by itself.
    """
    if not conn.autocommit:
        raise RuntimeError("sweep needs an autocommit connection; each step commits by itself")
    expired = expire_idle(conn)
    expiring = [
        row[0]
        for row in conn.execute(
            "SELECT sandbox_id FROM sandboxes WHERE kind = 'visitor' AND state = 'expiring'"
            " ORDER BY expires_at"
        )
    ]
    deleted = sum(remove(conn, memory, r, sandbox_id) for sandbox_id in expiring)
    result = SweepResult(expired=expired, deleted=deleted, retrying=len(expiring) - deleted)
    if expired or expiring:
        log.info(
            "sandbox sweep: %d expired, %d deleted, %d retrying",
            result.expired,
            result.deleted,
            result.retrying,
        )
    return result


def step(memory: MemoryLayer, r: redis.Redis) -> SweepResult | None:
    """One sweep on a fresh connection. A database outage is logged and skipped."""
    try:
        with connect(autocommit=True) as conn:
            return sweep(conn, memory, r)
    except psycopg.Error:
        log.exception("sandbox sweep: database unavailable; retrying next sweep")
        return None


def run(memory: MemoryLayer, config: Config, r: redis.Redis, stop: threading.Event) -> None:
    """Sweep at startup, then every ``sandbox.sweep_seconds`` until ``stop`` is set."""
    while True:
        step(memory, r)
        if stop.wait(config.sandbox.sweep_seconds):
            return


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        config = load_config()
    except ConfigError as exc:
        sys.exit(f"Startup aborted. {exc}")
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    r = outbox.redis_client()
    try:
        run(memory_from_config(config.hindsight), config, r, stop)
    finally:
        r.close()


if __name__ == "__main__":
    main()
