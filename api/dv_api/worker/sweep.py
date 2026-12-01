"""Stale message sweep (DV-033).

A message can stay ``queued`` when the enqueue after ingest failed (Redis down, process killed
between commit and enqueue) or when the broker lost the task. :func:`requeue_stale` re-enqueues
every ``queued`` row older than a grace period. Enqueuing twice is safe: the worker's claim
(``queued`` to ``processing``) lets only one delivery do the work.

A message can also stay ``processing`` when the worker died mid-task. Its claim is never retried
(that would risk a second model call); once it is older than the task's hard time limit it is
failed into the dead letter queue like any other failure, so the chat offers a retry.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

import psycopg

from .process import record_dead_letter

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SweepResult:
    requeued: list[UUID]
    failed: list[UUID]


def requeue_stale(
    conn: psycopg.Connection,
    enqueue: Callable[[UUID], None],
    *,
    queued_after_seconds: float,
    processing_after_seconds: float,
) -> SweepResult:
    """Re-enqueue old ``queued`` rows and fail abandoned ``processing`` rows.

    ``conn`` must not be inside a transaction.
    """
    with conn.transaction():
        queued = [
            row[0]
            for row in conn.execute(
                "SELECT message_id FROM messages WHERE status = 'queued'"
                " AND created_at < now() - %s * interval '1 second' ORDER BY created_at",
                (queued_after_seconds,),
            )
        ]
    requeued = []
    for message_id in queued:
        try:
            enqueue(message_id)
        except Exception:
            log.exception("sweep: re-enqueue of %s failed; next sweep retries", message_id)
            continue
        requeued.append(message_id)

    with conn.transaction():
        # processed_at is unset while processing, so the age is measured from created_at: a
        # message older than the queued grace plus the hard limit cannot still be running.
        stuck = conn.execute(
            "UPDATE messages SET status = 'failed'"
            " WHERE status = 'processing' AND created_at < now() - %s * interval '1 second'"
            " RETURNING message_id, sandbox_id, transaction_id",
            (processing_after_seconds,),
        ).fetchall()
        for message_id, sandbox_id, transaction_id in stuck:
            record_dead_letter(
                conn,
                sandbox_id,
                message_id,
                reason="timeout",
                error="abandoned while processing (worker lost)",
                attempts=1,
                transaction_id=transaction_id,
            )
    if requeued or stuck:
        log.info("sweep: re-enqueued %d, failed %d abandoned", len(requeued), len(stuck))
    return SweepResult(requeued, [row[0] for row in stuck])
