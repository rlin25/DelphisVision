"""Stale message sweep (DV-033).

A message can stay ``queued`` when the enqueue after ingest failed (Redis down, process killed
between commit and enqueue) or when the broker lost the task. :func:`requeue_stale` re-enqueues
every ``queued`` row older than a grace period. Enqueuing twice is safe: the worker's claim
(``queued`` to ``processing``) lets only one delivery do the work.

A message can also stay ``processing`` when the worker died mid-task. Its claim is never retried
(that would risk a second model call); once it is older than the task's hard time limit it is
failed into the dead letter queue like any other failure, so the chat offers a retry.

A retried message (``POST /messages/{id}/retry``, DV-074) is queued again long after it was
created, so its age is measured from the retry: the ``resolved_at`` of its latest dead letter.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

import psycopg

from .process import record_dead_letter

log = logging.getLogger(__name__)

# When the message last entered the queue: created, or re-queued by a retry.
_SINCE = (
    "greatest(m.created_at, (SELECT max(d.resolved_at) FROM dead_letters d"
    " WHERE d.message_id = m.message_id))"
)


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
                "SELECT m.message_id FROM messages m WHERE m.status = 'queued'"
                f" AND {_SINCE} < now() - %s * interval '1 second' ORDER BY m.created_at",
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
        # processed_at is unset while processing, so the age is measured from created_at (or the
        # last retry): a message older than the queued grace plus the hard limit cannot still be
        # running.
        stuck = conn.execute(
            "UPDATE messages m SET status = 'failed'"
            f" WHERE m.status = 'processing' AND {_SINCE} < now() - %s * interval '1 second'"
            " RETURNING m.message_id, m.sandbox_id, m.transaction_id",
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
