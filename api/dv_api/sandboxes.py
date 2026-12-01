"""Visitor sandboxes: admission, provisioning and the warm pool (DV-021).

Contract: ``contracts/ghost-state-machine.md`` section 8, ``contracts/config.yaml`` (``sandbox``,
``sessions``, ``hindsight.clone``).

* **Admission.** The per-IP limit, the visitor capacity and the claim of a warm sandbox are decided
  in one transaction under one advisory lock, so simultaneous visitors cannot slip past a limit. A
  visitor who needs a fresh sandbox reserves it there (``provisioning``, with its session).
* **Provisioning.** The seed's rows are copied in a single transaction while Hindsight clones the
  seed bank in parallel, within ``sandbox.provision_timeout_seconds``. If either fails, the sandbox
  is marked ``deleted``, its rows and session are removed (so the failure is not charged to the
  visitor's address) and the bank is deleted once the clone call has returned.
* **Warm pool.** A warm sandbox is a ``ready`` visitor sandbox that has no session. It is fully
  provisioned, so claiming one needs nothing from Hindsight. It does not count toward
  ``max_active_visitor_sandboxes``, and its idle hour starts when it is claimed. Unclaimed ones
  expire after a day like any other sandbox, so the pool follows seed reloads.
* **Crashes.** A reservation expires shortly after its deadline. From then on it uses no capacity,
  and :func:`reap_stranded` cleans it up.

Connections must be in autocommit mode: each step here commits its own transaction.
"""

import logging
import threading
import time
import uuid
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import psycopg
from psycopg.pq import TransactionStatus

from dv_api.config import Config
from dv_api.memory import CLONE_SETTLE_SECONDS, MemoryLayer

log = logging.getLogger(__name__)

WARM_TTL_SECONDS = 86400

_ADMISSION_LOCK = 0x44565341  # "DVSA"

# The rows section 8 says to copy, parents before children. sandbox_id is replaced.
_COPIED_COLUMNS = {
    "people": "person_id, name, role, team",
    "decisions": (
        "decision_id, title, team, owner_id, status, current_version, created_at, updated_at"
    ),
    "decision_versions": (
        "decision_id, version, kind, text, confidence, author_id, source_message_id,"
        " source_quote, ghost_id, created_at"
    ),
    "decision_people": "decision_id, person_id, involvement",
    "decision_edges": "from_decision, to_decision, kind, created_at",
    "decision_evidence": (
        "decision_id, version, status, quotes, history, hindsight_memory_id, operation_id,"
        " reconciled, attempts, updated_at"
    ),
}

# A sandbox a visitor is using (or waiting for), and one that is waiting for a visitor.
_HAS_SESSION = "EXISTS (SELECT 1 FROM sessions s WHERE s.sandbox_id = b.sandbox_id)"
_LIVE = "b.kind = 'visitor' AND b.state IN ('provisioning', 'ready') AND b.expires_at > now()"


class SessionLimitReached(Exception):
    """Too many new sessions from this address in the last hour."""

    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__(f"retry in {retry_after_seconds} s")
        self.retry_after_seconds = retry_after_seconds


class AtCapacity(Exception):
    """``max_active_visitor_sandboxes`` visitors are already active."""


class ProvisioningFailed(Exception):
    """The sandbox could not be built. Whatever was built has been or is being removed."""


@dataclass(frozen=True)
class Session:
    session_id: UUID
    sandbox_expires_at: datetime


def resume_session(conn: psycopg.Connection, session_id: UUID) -> Session | None:
    """The session, if its sandbox is still usable.

    Section 8 lists what extends a sandbox's life. Resuming is not on the list.
    """
    row = conn.execute(
        "UPDATE sessions s SET last_seen_at = now() FROM sandboxes b"
        " WHERE s.session_id = %s AND b.sandbox_id = s.sandbox_id AND b.kind = 'visitor'"
        " AND b.state = 'ready' AND b.expires_at > now()"
        " RETURNING b.expires_at",
        (session_id,),
    ).fetchone()
    return Session(session_id, row[0]) if row else None


def active_sandbox(conn: psycopg.Connection, session_id: UUID) -> UUID | None:
    """The sandbox behind a session, if it is one :func:`resume_session` would resume.

    A read-only lookup for the sandbox reads (``/graph``, ``/decisions``, ``/usage``): reading
    does not extend the sandbox's life (section 8).
    """
    row = conn.execute(
        "SELECT b.sandbox_id FROM sessions s JOIN sandboxes b USING (sandbox_id)"
        " WHERE s.session_id = %s AND b.kind = 'visitor' AND b.state = 'ready'"
        " AND b.expires_at > now()",
        (session_id,),
    ).fetchone()
    return row[0] if row else None


def start_session(
    conn: psycopg.Connection, memory: MemoryLayer, config: Config, ip_hash: str
) -> Session:
    """A new session on a ready sandbox: a warm one if there is one, else a fresh one.

    Raises SessionLimitReached, AtCapacity or ProvisioningFailed.
    """
    _require_autocommit(conn)
    ttl = config.sandbox.idle_ttl_seconds
    with conn.transaction():
        _lock_admission(conn)
        _check_limits(conn, config, ip_hash)
        warm = conn.execute(
            "UPDATE sandboxes SET last_active_at = now(),"
            " expires_at = now() + %s * interval '1 second'"
            " WHERE sandbox_id = (SELECT b.sandbox_id FROM sandboxes b"
            f"  WHERE {_LIVE} AND b.state = 'ready' AND NOT {_HAS_SESSION}"
            "  ORDER BY b.created_at LIMIT 1 FOR UPDATE SKIP LOCKED)"
            " RETURNING sandbox_id, expires_at",
            (ttl,),
        ).fetchone()
        sandbox_id = warm[0] if warm else _reserve(conn, config)
        row = conn.execute(
            "INSERT INTO sessions (sandbox_id, ip_hash) VALUES (%s, %s) RETURNING session_id",
            (sandbox_id, ip_hash),
        ).fetchone()
        assert row is not None
    expires_at = warm[1] if warm else _provision(conn, memory, config, sandbox_id, ttl)
    return Session(row[0], expires_at)


def refill_one(conn: psycopg.Connection, memory: MemoryLayer, config: Config) -> bool:
    """Add one warm sandbox if the pool is short. Returns whether it did.

    Waits its turn while a visitor's own clone is running: simultaneous clones slow each other
    down (SPIKE S7). Raises ProvisioningFailed.
    """
    _require_autocommit(conn)
    with conn.transaction():
        _lock_admission(conn)
        row = conn.execute(
            f"SELECT count(*) FILTER (WHERE NOT {_HAS_SESSION}),"
            f" count(*) FILTER (WHERE {_HAS_SESSION} AND b.state = 'provisioning')"
            f" FROM sandboxes b WHERE {_LIVE}"
        ).fetchone()
        assert row is not None
        warm, visitors_waiting = row
        if warm >= config.hindsight.clone.warm_pool_size or visitors_waiting:
            return False
        sandbox_id = _reserve(conn, config)
    _provision(conn, memory, config, sandbox_id, WARM_TTL_SECONDS)
    return True


def reap_stranded(conn: psycopg.Connection, memory: MemoryLayer) -> int:
    """Remove sandboxes whose process died while provisioning them. Returns how many."""
    _require_autocommit(conn)
    stranded = conn.execute(
        "SELECT sandbox_id, bank_id FROM sandboxes"
        " WHERE kind = 'visitor' AND state = 'provisioning' AND expires_at <= now()"
    ).fetchall()
    reaped = 0
    for sandbox_id, bank_id in stranded:
        if _discard_rows(conn, sandbox_id):
            _delete_bank(memory, bank_id)
            reaped += 1
    return reaped


# ---------------------------------------------------------------------------
# Admission
# ---------------------------------------------------------------------------


def _require_autocommit(conn: psycopg.Connection) -> None:
    if not conn.autocommit or conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("needs an idle autocommit connection; each step commits by itself")


def _lock_admission(conn: psycopg.Connection) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (_ADMISSION_LOCK,))


def _check_limits(conn: psycopg.Connection, config: Config, ip_hash: str) -> None:
    # The limit-th most recent session, if it is inside the hour. A slot opens when it leaves.
    row = conn.execute(
        "SELECT ceil(extract(epoch FROM created_at + interval '1 hour' - now()))::int"
        " FROM sessions WHERE ip_hash = %s AND created_at > now() - interval '1 hour'"
        " ORDER BY created_at DESC OFFSET %s LIMIT 1",
        (ip_hash, config.sessions.new_sessions_per_ip_per_hour - 1),
    ).fetchone()
    if row is not None:
        raise SessionLimitReached(row[0])
    active = conn.execute(
        f"SELECT count(*) FROM sandboxes b WHERE {_LIVE} AND {_HAS_SESSION}"
    ).fetchone()
    assert active is not None
    if active[0] >= config.sandbox.max_active_visitor_sandboxes:
        raise AtCapacity


def _reserve(conn: psycopg.Connection, config: Config) -> UUID:
    sandbox_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO sandboxes (sandbox_id, kind, bank_id, expires_at)"
        " VALUES (%s, 'visitor', %s, now() + %s * interval '1 second')",
        (
            sandbox_id,
            f"{config.hindsight.bank_prefix}{sandbox_id}",
            # Past the point where a live process could still be cloning into the bank.
            config.sandbox.provision_timeout_seconds + CLONE_SETTLE_SECONDS,
        ),
    )
    return sandbox_id


# ---------------------------------------------------------------------------
# Provisioning
# ---------------------------------------------------------------------------


def _provision(
    conn: psycopg.Connection,
    memory: MemoryLayer,
    config: Config,
    sandbox_id: UUID,
    ttl_seconds: int,
) -> datetime:
    """Build a reserved sandbox and mark it ready. Returns when it expires."""
    timeout = config.sandbox.provision_timeout_seconds
    deadline = time.monotonic() + timeout
    seed_bank = config.seed.seed_bank_id
    bank_id = f"{config.hindsight.bank_prefix}{sandbox_id}"
    clone: Future[None] = Future()
    _background(_run_clone, memory, seed_bank, bank_id, clone)
    try:
        _copy_seed_rows(conn, seed_bank, sandbox_id, timeout)
        clone.result(timeout=max(0.0, deadline - time.monotonic()))
        row = conn.execute(
            "UPDATE sandboxes SET state = 'ready', last_active_at = now(),"
            " expires_at = now() + %s * interval '1 second'"
            " WHERE sandbox_id = %s AND state = 'provisioning' RETURNING expires_at",
            (ttl_seconds, sandbox_id),
        ).fetchone()
        if row is None:
            raise RuntimeError("the reservation was reaped before provisioning finished")
        return row[0]
    except Exception as exc:
        log.exception("sandboxes: provisioning %s failed", sandbox_id)
        try:
            _discard_rows(conn, sandbox_id)
        except psycopg.Error:
            log.exception("sandboxes: %s left for the reaper", sandbox_id)
        _background(_delete_bank_after, clone, memory, bank_id)
        raise ProvisioningFailed(str(sandbox_id)) from exc


def copy_seed_rows(
    conn: psycopg.Connection, seed_bank: str, sandbox_id: UUID, timeout_seconds: float
) -> None:
    """Copy the ready seed sandbox's rows into ``sandbox_id`` and match its ``decision_seq``.

    The target must have no graph rows. Runs in its own transaction, or as a savepoint inside the
    caller's (``make reset-live`` wipes and refills the Slack sandbox in one). Raises LookupError
    when there is no ready seed sandbox for ``seed_bank``.
    """
    _copy_seed_rows(conn, seed_bank, sandbox_id, timeout_seconds)


def _copy_seed_rows(
    conn: psycopg.Connection, seed_bank: str, sandbox_id: UUID, timeout_seconds: float
) -> None:
    with conn.transaction():
        conn.execute(
            "SELECT set_config('statement_timeout', %s, true)", (str(int(timeout_seconds * 1000)),)
        )
        # The seed loader updates this row first, so the lock keeps a reload out of our copy.
        seed = conn.execute(
            "SELECT sandbox_id, decision_seq FROM sandboxes"
            " WHERE bank_id = %s AND kind = 'seed' AND state = 'ready' FOR SHARE",
            (seed_bank,),
        ).fetchone()
        if seed is None:
            raise LookupError(f"no ready seed sandbox for bank {seed_bank!r}; run the seed loader")
        for table, columns in _COPIED_COLUMNS.items():
            conn.execute(
                f"INSERT INTO {table} (sandbox_id, {columns})"
                f" SELECT %s, {columns} FROM {table} WHERE sandbox_id = %s",
                (sandbox_id, seed[0]),
            )
        conn.execute(
            "UPDATE sandboxes SET decision_seq = %s WHERE sandbox_id = %s", (seed[1], sandbox_id)
        )


def _discard_rows(conn: psycopg.Connection, sandbox_id: UUID) -> bool:
    """Mark an unfinished sandbox deleted and remove its rows. False if it was not unfinished."""
    with conn.transaction():
        row = conn.execute(
            "UPDATE sandboxes SET state = 'deleted'"
            " WHERE sandbox_id = %s AND state = 'provisioning' RETURNING 1",
            (sandbox_id,),
        ).fetchone()
        if row is None:
            return False
        # Decisions cascade to versions, decision_people, edges and evidence.
        for table in ("sessions", "decisions", "people"):
            conn.execute(f"DELETE FROM {table} WHERE sandbox_id = %s", (sandbox_id,))
    return True


def _background(target: object, *args: object) -> None:
    # Daemon threads: a hung Hindsight call must not keep the process from exiting.
    threading.Thread(target=target, args=args, daemon=True).start()  # type: ignore[arg-type]


def _run_clone(memory: MemoryLayer, source: str, target: str, done: "Future[None]") -> None:
    try:
        memory.clone_bank(source, target)
    except BaseException as exc:
        done.set_exception(exc)
    else:
        done.set_result(None)


def _delete_bank_after(clone: "Future[None]", memory: MemoryLayer, bank_id: str) -> None:
    """Delete the bank once the clone call has ended, so a late clone cannot outlive it."""
    clone.exception()
    _delete_bank(memory, bank_id)


def _delete_bank(memory: MemoryLayer, bank_id: str) -> None:
    try:
        memory.delete_bank(bank_id)
    except Exception:
        log.exception("sandboxes: could not delete bank %s", bank_id)
