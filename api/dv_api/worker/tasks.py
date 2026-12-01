"""Celery task bindings. Loaded by the worker process only (``include`` in :mod:`.app`)."""

import logging
from functools import cache
from uuid import UUID

from dv_api.classifier import AnthropicModelClient
from dv_api.config import load_config
from dv_api.db import connect
from dv_api.enqueue import enqueue_process_message
from dv_api.ghost_lifecycle import expire_ghosts
from dv_api.memory import memory_from_config
from dv_api.outbox import redis_client
from dv_api.outbox import sweep as publish_outbox

from .app import (
    EXPIRE_TASK_NAME,
    QUEUED_GRACE_SECONDS,
    SWEEP_TASK_NAME,
    TASK_TIME_LIMIT_SECONDS,
    celery_app,
)
from .process import ADVERSARY_TASK_NAME, PROCESS_TASK_NAME, WorkerDeps, process_message
from .sweep import requeue_stale

log = logging.getLogger(__name__)


def _enqueue_adversary(ghost_id: str) -> None:
    celery_app.send_task(ADVERSARY_TASK_NAME, args=[ghost_id])


@cache
def worker_deps() -> WorkerDeps:
    """Built once per worker process from the runtime config. Tests replace this."""
    config = load_config()
    return WorkerDeps(
        config=config,
        memory=memory_from_config(config.hindsight),
        client=AnthropicModelClient(config.llm),
        redis=redis_client(),
        enqueue_adversary=_enqueue_adversary,
    )


@celery_app.task(name=PROCESS_TASK_NAME)
def process_message_task(message_id: str) -> str:
    """``dv.process_message(message_id)``: steps a to i. Returns the message's final status."""
    with connect() as conn:
        outcome = process_message(conn, UUID(message_id), worker_deps())
    log.info("process_message: %s -> %s", message_id, outcome.status)
    return outcome.status


@celery_app.task(name=SWEEP_TASK_NAME)
def sweep_stale_messages() -> int:
    """Re-enqueue stale ``queued`` messages; fail ``processing`` ones the worker abandoned."""
    with connect() as conn:
        result = requeue_stale(
            conn,
            enqueue_process_message,
            queued_after_seconds=QUEUED_GRACE_SECONDS,
            processing_after_seconds=QUEUED_GRACE_SECONDS + 2 * TASK_TIME_LIMIT_SECONDS,
        )
    return len(result.requeued)


@celery_app.task(name=EXPIRE_TASK_NAME)
def expire_ghosts_task() -> int:
    """``dv.expire_ghosts``: expire overdue pending ghosts, then publish their events.

    The publish is best effort: rows it misses stay unpublished for the outbox sweeper.
    """
    with connect() as conn:
        expired = expire_ghosts(conn)
        if expired:
            try:
                publish_outbox(conn, redis_client())
            except Exception:
                log.exception("expire_ghosts: publish failed; the outbox sweeper retries")
    return expired
