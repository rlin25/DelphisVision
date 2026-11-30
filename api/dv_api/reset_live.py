"""``make reset-live``: put the Slack owner sandbox back to the seed state (DV-083).

Contract: ``contracts/slack-contract.md`` (one fixed sandbox, ``config.slack.owner_demo_sandbox``,
kind ``slack``, no expiry, seeded like any other), ``ACCEPTANCE.md`` Script B step 1.

The owner sandbox is the ``kind = 'slack'`` sandbox whose ``bank_id`` is
``hindsight.bank_prefix + slack.owner_demo_sandbox`` (``dv-slack-live``), the same row the Slack
adapter looks up. One run:

1. Creates the sandbox if it is missing, otherwise takes it out of service (``provisioning``), so
   Slack ingest drops messages instead of feeding a half-reset sandbox.
2. Deletes its Hindsight bank and clones it again from the seed bank (``seed.seed_bank_id``).
3. In one transaction, under the sandbox's row lock and its outbox publish lock: removes its review
   actions, ghosts, messages, events and graph rows, copies the seed rows the way a visitor
   sandbox is provisioned, deletes its Redis stream, writes one ``system.resync`` event (reason
   ``sandbox_reprovisioned``) and marks it ``ready``.
4. Publishes that event, so every open ``/live`` viewer discards its state and refetches the graph.

``event_counter`` is never reset: the resync event gets a ``seq`` above any ``Last-Event-ID`` a
viewer holds, so a viewer that is connected, or reconnects, cannot mistake the new stream for the
old one. Running it again is harmless; a run that fails part way leaves the sandbox out of service
until a run succeeds.

Run with ``python -m dv_api.reset_live`` (reads DATABASE_URL, REDIS_URL and DV_CONFIG_PATH). The
seed sandbox (``python -m dv_api.seed``) and the seed bank must already exist.
"""

import logging
import sys
import uuid
from dataclasses import dataclass
from uuid import UUID

import psycopg
import redis
from psycopg.pq import TransactionStatus

from dv_api import outbox
from dv_api.config import Config, ConfigError, load_config
from dv_api.db import connect
from dv_api.memory import MemoryLayer, memory_from_config
from dv_api.sandboxes import copy_seed_rows

log = logging.getLogger(__name__)

# Bound on the copy statements. Generous: nobody is waiting on a visitor's 6 s budget here.
COPY_TIMEOUT_SECONDS = 60.0

# Children before parents. Decisions cascade to versions, decision_people, edges and evidence.
_WIPED_TABLES = ("review_actions", "ghosts", "messages", "event_log", "decisions", "people")


@dataclass(frozen=True)
class ResetResult:
    sandbox_id: UUID
    created: bool
    decisions: int
    resync_seq: int
    published: bool


def owner_bank_id(config: Config) -> str:
    """The owner sandbox's bank, which is also its key in ``sandboxes``."""
    return f"{config.hindsight.bank_prefix}{config.slack.owner_demo_sandbox}"


def reset_live(
    conn: psycopg.Connection, r: redis.Redis, memory: MemoryLayer, config: Config
) -> ResetResult:
    """Restore the owner sandbox to the seed state. ``conn`` must be an idle autocommit connection.

    Raises LookupError if there is no ready seed sandbox, MemoryLayerError if the bank cannot be
    rebuilt, and psycopg or Redis errors as they come. On any error the sandbox stays out of
    service; running again repairs it.
    """
    if not conn.autocommit or conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("needs an idle autocommit connection; each step commits by itself")
    bank_id = owner_bank_id(config)

    with conn.transaction():
        row = conn.execute(
            "INSERT INTO sandboxes (kind, state, bank_id) VALUES ('slack', 'provisioning', %s)"
            " ON CONFLICT (bank_id) DO UPDATE SET state = 'provisioning'"
            " WHERE sandboxes.kind = 'slack'"
            " RETURNING sandbox_id, xmax = 0",
            (bank_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError(f"bank {bank_id!r} belongs to a sandbox that is not kind 'slack'")
    sandbox_id, created = row
    log.info("reset-live: sandbox %s (%s) out of service", sandbox_id, bank_id)

    memory.delete_bank(bank_id)
    memory.clone_bank(config.seed.seed_bank_id, bank_id)
    log.info("reset-live: bank %s cloned from %s", bank_id, config.seed.seed_bank_id)

    with conn.transaction():
        # Writers of this sandbox's events lock its row (next_event_seq), and publishers take the
        # publish lock, so nothing is added to the stream between its deletion and our commit.
        conn.execute("SELECT 1 FROM sandboxes WHERE sandbox_id = %s FOR UPDATE", (sandbox_id,))
        outbox.lock_publishing(conn, sandbox_id)
        for table in _WIPED_TABLES:
            conn.execute(f"DELETE FROM {table} WHERE sandbox_id = %s", (sandbox_id,))
        copy_seed_rows(conn, config.seed.seed_bank_id, sandbox_id, COPY_TIMEOUT_SECONDS)
        r.delete(outbox.stream_key(sandbox_id))
        seq = outbox.write_event(
            conn,
            sandbox_id,
            "system.resync",
            transaction_id=uuid.uuid4(),
            origin="system",
            payload={"reason": "sandbox_reprovisioned"},
        )
        conn.execute(
            "UPDATE sandboxes SET state = 'ready', last_active_at = now() WHERE sandbox_id = %s",
            (sandbox_id,),
        )
        count = conn.execute(
            "SELECT count(*) FROM decisions WHERE sandbox_id = %s", (sandbox_id,)
        ).fetchone()
        assert count is not None

    try:
        published = outbox.publish_sandbox(conn, r, sandbox_id) > 0
    except (redis.RedisError, psycopg.Error):
        # The outbox sweeper publishes it on its next pass.
        log.exception("reset-live: resync event left for the outbox sweeper")
        published = False
    return ResetResult(sandbox_id, bool(created), int(count[0]), seq, published)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        config = load_config()
    except ConfigError as exc:
        sys.exit(f"reset-live aborted. {exc}")
    r = outbox.redis_client()
    try:
        with connect(autocommit=True) as conn:
            result = reset_live(conn, r, memory_from_config(config.hindsight), config)
    except LookupError as exc:
        sys.exit(f"reset-live failed: {exc}")
    finally:
        r.close()
    print(
        f"{'created' if result.created else 'reset'} {owner_bank_id(config)}"
        f" (sandbox {result.sandbox_id}): {result.decisions} decisions from the seed;"
        f" system.resync seq {result.resync_seq}"
        f" {'published' if result.published else 'queued for the outbox sweeper'}"
    )


if __name__ == "__main__":
    main()
