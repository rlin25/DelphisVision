"""The boundary between ingest and the message worker.

``POST /messages`` (and later the Slack adapter) commit a ``messages`` row with status ``queued``
and then hand its ID to an :class:`Enqueuer`. The API calls whatever enqueuer sits on
``app.state.enqueue_message``; tests put a fake there.

DV-033 backs :func:`enqueue_process_message` with the Celery task named :data:`PROCESS_MESSAGE_TASK`
(``dv.process_message``), whose single argument is the message ID as a string. Until then nothing
consumes the queue and the row stays ``queued``.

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
    """Queue ``dv.process_message`` for a committed message. No worker exists before DV-033."""
    log.warning("no worker is wired yet; message %s stays queued", message_id)
