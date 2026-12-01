"""The boundary between ingest and the message worker.

``POST /messages`` (and later the Slack adapter) commit a ``messages`` row with status ``queued``
and then hand its ID to an :class:`Enqueuer`. The API calls whatever enqueuer sits on
``app.state.enqueue_message``; tests put a fake there.

:func:`enqueue_process_message` sends the Celery task named :data:`PROCESS_MESSAGE_TASK`
(``dv.process_message``, defined in ``dv_api.worker.tasks``) by name; its single argument is the
message ID as a string. If the broker refuses it, the row stays ``queued`` and the worker's stale
sweep re-enqueues it.

The worker must claim the row (``UPDATE messages SET status = 'processing' WHERE message_id = %s
AND status = 'queued'``) before doing any work, so a message that is enqueued twice, for example
by a sweep re-enqueuing stale ``queued`` rows, is still processed once.
"""

import logging
from typing import Protocol
from uuid import UUID

log = logging.getLogger(__name__)

PROCESS_MESSAGE_TASK = "dv.process_message"


class Enqueuer(Protocol):
    def __call__(self, message_id: UUID) -> None:
        """Queue ``process_message(message_id)``. Raises if the broker refused it."""


def enqueue_process_message(message_id: UUID) -> None:
    """Queue ``dv.process_message`` for a committed message on the Celery broker."""
    from dv_api.worker.app import celery_app  # deferred: the broker URL is read at import

    celery_app.send_task(PROCESS_MESSAGE_TASK, args=[str(message_id)])
    log.debug("enqueued %s for %s", PROCESS_MESSAGE_TASK, message_id)
